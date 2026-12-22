"""Fictional inbox and case records for an isolated, disposable dashboard store."""

from support_backend.campus import campus_from_text
from support_backend.db import SupportStore
from support_backend.filters import FilterDecision
from support_backend.schema import IngestResult, StaffCaseSnapshot

_ACCOUNT = "library-demo"
_OPERATOR = "desk"


def seed_inbox(store: SupportStore) -> None:
    """Seed an empty demo store without starting delivery or triage work."""
    now = store.now()

    def receive(topic: str, text: str, seconds_ago: int, *, category: str = "question") -> IngestResult:
        at = now - seconds_ago
        return store.ingest_event(
            {
                "to_user": _ACCOUNT,
                "from_user": f"demo-reader-{topic}",
                "msg_id": f"demo-{topic}-{seconds_ago}",
                "msg_type": "text",
                "content": text,
                "create_time": str(int(at)),
            },
            FilterDecision(category=category, reason="dashboard_demo", normalized_text=text),
            received_at_epoch=at,
        )

    def question(topic: str, text: str, seconds_ago: int, *, case_id: int | None = None) -> IngestResult:
        event = receive(topic, text, seconds_ago)
        batch = event.batch
        assert batch is not None
        at = event.received_at_epoch
        flushed = store.flush_batch(batch.batch_id, now_epoch=at)
        assert flushed is not None
        if case_id is not None and flushed.staff_case_id is None:
            store.append_followup_to_staff_case(
                case_id, merged_text=text, source_batch_id=batch.batch_id,
                source_event_seq=event.seq, now_epoch=at,
            )
        else:
            store.finish_debounce_dispatch(flushed.batch, event.maintenance_epoch)
        return event

    def new_case(topic: str, title: str, text: str, seconds_ago: int) -> StaffCaseSnapshot:
        event = receive(topic, text, seconds_ago)
        assert event.batch is not None
        store.flush_batch(event.batch.batch_id, now_epoch=event.received_at_epoch)
        case = store.create_campus_case(
            campus=campus_from_text(text), needs_campus=False,
            account_id=_ACCOUNT, reader_id=event.batch.reader_id, summary=title, latest_message=text,
            source_event_seq=event.seq, source_batch_id=event.batch.batch_id, now_epoch=event.received_at_epoch,
        )
        assert case is not None
        return case

    def staff_reply(case: StaffCaseSnapshot, text: str, seconds_ago: int) -> None:
        at = now - seconds_ago
        store.record_outbound_reply(
            account_id=_ACCOUNT, reader_id=case.reader_id, trigger_kind="staff_case_reply",
            trigger_ref_id=case.case_id, outbox_case_id=case.case_id,
            outbox_reader_event_seq=store.latest_reader_event_seq(_ACCOUNT, case.reader_id),
            content=text, delivery_mode="demo", status="sent", operator_username=_OPERATOR, now_epoch=at,
        )
        store.mark_staff_case_replied(case.case_id, text, operator_username=_OPERATOR, now_epoch=at)

    lost = new_case("lost-folder", "协助寻找遗落的文件袋", "我下午在期刊阅览区落了个文件袋，能帮忙找一下吗？", 65 * 60)
    staff_reply(lost, "您好，请问您当时坐在哪一带？文件袋有什么明显特征？", 60 * 60)
    question("lost-folder", "我坐在靠窗的长桌，文件袋上贴着蓝色圆贴。", 12 * 60, case_id=lost.case_id)

    new_case("scanner", "扫描仪卡纸", "桑浦山校区二楼的扫描仪卡纸了，能请老师过来看看吗？", 43 * 60)
    new_case("return", "已还图书仍显示在借", "昨天还了两本书，有一本还在借阅列表里，麻烦帮我核对一下。", 26 * 60)
    new_case("study-room", "研讨室门锁无法打开", "东海岸校区的研讨室预约成功了，到时间刷卡还是打不开门。", 18 * 60)

    question("locker", "临时寄存柜关不上了，我的东西还在里面，能来帮我看一下吗？", 9 * 60)

    access = new_case("database-access", "校外访问数据库时登录循环", "校外打开数据库，登录成功后又跳回登录页。", 38 * 60)
    store.transfer_staff_case(
        access.case_id, expected_department="circulation", target_department="technology",
        actor=_OPERATOR, reason="登录后反复返回认证页，请检查校外访问的认证跳转。",
    )

    waiting = new_case("hold-pickup", "协助核对预约取书通知", "我收到预约到馆通知，但不知道该去哪里取书。", 45 * 60)
    staff_reply(waiting, "请先看通知里的取书地点。如果没有显示地点，请告诉我们通知上写的馆区。", 29 * 60)

    closed = new_case("reading-lamp", "阅览桌台灯已修复", "阅览区靠窗那排长桌，第二盏台灯不亮了。", 85 * 60)
    store.close_staff_case(
        closed.case_id, resolution_note="已更换灯泡并确认台灯恢复正常。",
        closed_by=_OPERATOR, now_epoch=now - 70 * 60,
    )

    for topic, text, answer, status, seconds_ago in (
        ("shelf-location", "馆藏检索里哪一项能告诉我书在哪里？",
         "您好，先打开图书详情，查看馆藏地点和索书号，再到对应区域按索书号找书。", "sent", 17 * 60),
        ("old-newspaper", "我想查十几年前的校报，能按年份找吗？",
         "您好，可以先按报刊名称检索，再看馆藏记录里的年份范围。若没有找到，可以告诉我们大概是哪一年。",
         "shadow", 6 * 60),
    ):
        event = question(topic, text, seconds_ago)
        assert event.batch is not None
        store.record_triage_run(
            batch_id=event.batch.batch_id, account_id=_ACCOUNT, reader_id=event.batch.reader_id,
            generation=event.batch.generation, clarified_already=False, stage_path="tier2_short",
            decision_route="public_qa", decision_confidence=0.93, decision_duration_ms=860,
            reply_preview=answer, now_epoch=event.received_at_epoch + 10,
        )
        reply_id = store.record_outbound_reply(
            account_id=_ACCOUNT, reader_id=event.batch.reader_id, trigger_kind="tier2_short",
            trigger_ref_id=event.batch.batch_id, outbox_event_seq=event.seq, outbox_reader_event_seq=event.seq,
            content=answer, delivery_mode="shadow" if status == "shadow" else "demo", status=status,
            now_epoch=event.received_at_epoch + 15,
        )
        if status == "shadow":
            assert store.get_inbox_shadow_reply_target(event.seq, reply_id) is not None

    question("accessible-signage", "希望入口的楼层导览能加一版大字地图，现在站远一点就看不清了。", 15 * 60)
    feedback = question("quiet-zone", "建议把静音阅览区的标识放到入口，现在坐下来以后才看得到。", 23 * 60)
    store.convert_inbound_event_to_feedback(
        feedback.seq, operator_username=_OPERATOR, now_epoch=feedback.received_at_epoch + 60,
    )

    alert = receive("water-leak", "北侧自习区天花板在漏水，水已经流到地插旁边了。", 4 * 60, category="emergency")
    assert alert.staff_case_id is not None
    store.record_outbound_reply(
        account_id=_ACCOUNT, reader_id="demo-reader-water-leak", trigger_kind="emergency",
        trigger_ref_id=alert.staff_case_id, outbox_event_seq=alert.seq, outbox_reader_event_seq=alert.seq,
        content="请先远离积水和插座，不要触碰附近电器，并按馆内标识联系现场工作人员。",
        delivery_mode="demo", status="sent", consume_inbound_event_seq=alert.seq,
        now_epoch=alert.received_at_epoch + 15,
    )

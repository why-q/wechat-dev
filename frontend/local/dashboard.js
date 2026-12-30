    const list = document.querySelector("#messages");
    const status = document.querySelector("#status");

    function render(messages) {
      if (messages.length === 0) {
        const empty = document.createElement("p");
        empty.className = "empty";
        empty.textContent = "尚未收到文字消息。发送消息后，本页面会自动更新。";
        list.replaceChildren(empty);
        return;
      }
      const cards = messages.map((message) => {
        const card = document.createElement("article");
        const time = document.createElement("time");
        time.dateTime = message.timestamp;
        time.textContent = new Date(message.timestamp).toLocaleString();
        const incomingLabel = document.createElement("p");
        incomingLabel.className = "label";
        incomingLabel.textContent = "收到的消息";
        const incomingText = document.createElement("p");
        incomingText.className = "message-text";
        incomingText.textContent = message.text;
        const replyBox = document.createElement("div");
        replyBox.className = "reply";
        const replyLabel = document.createElement("p");
        replyLabel.className = "label";
        replyLabel.textContent = "RAG 回答";
        const replyStatus = document.createElement("p");
        replyStatus.className = "reply-status";
        const replyStatusLabels = { pending: "正在检索并生成回答", accepted: "客服接口已接受", failed: "生成或发送失败", unknown: "送达状态未确认" };
        replyStatus.textContent = `发送状态：${replyStatusLabels[message.reply_status] || "未知"}`;
        const replyText = document.createElement("p");
        replyText.className = "reply-text";
        replyText.textContent = message.reply;
        replyBox.append(replyLabel, replyStatus, replyText);
        card.append(time, incomingLabel, incomingText, replyBox);
        return card;
      });
      list.replaceChildren(...cards);
    }

    async function refresh() {
      try {
        const response = await fetch("/messages", { cache: "no-store" });
        if (!response.ok) throw new Error("message list unavailable");
        render(await response.json());
        status.textContent = "每 2 秒自动更新";
      } catch {
        status.textContent = "暂时无法连接本机服务";
      }
    }

    refresh();
    window.setInterval(refresh, 2000);
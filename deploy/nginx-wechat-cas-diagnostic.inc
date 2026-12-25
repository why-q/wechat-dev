# Temporary server-scope include. Only the existing workbench can authorize admins.
location = /_wechat_cas_check_admin {
    internal;
    access_log off;
    error_log /dev/null;
    proxy_pass_request_body off;
    proxy_pass_request_headers off;
    proxy_set_header Content-Length "";
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto https;
    proxy_set_header Cookie "library_dashboard_session=$cookie_library_dashboard_session";
    proxy_buffering off;
    proxy_pass http://127.0.0.1:8090/dashboard/admin/users;
}

location @wechat_cas_check_login {
    access_log off;
    error_log /dev/null;
    add_header Cache-Control no-store always;
    add_header Referrer-Policy no-referrer always;
    return 303 /dashboard/login?next=/dashboard/admin/sso-check;
}

location ^~ /dashboard/admin/sso-check {
    access_log off;
    error_log /dev/null;
    if ($scheme != https) { return 403; }
    if ($request_method != GET) { return 405; }
    auth_request /_wechat_cas_check_admin;
    error_page 401 = @wechat_cas_check_login;
    # Never forward dashboard credentials, Authorization or a client-supplied nonce header.
    set $cas_check_nonce "";
    if ($http_cookie ~ "(?:^|; *)__Host-stu_cas_check=([A-Za-z0-9_-]{43})(?:;|$)") {
        set $cas_check_nonce $1;
    }
    proxy_pass_request_headers off;
    proxy_pass_request_body off;
    proxy_set_header Content-Length "";
    proxy_set_header Host $host;
    proxy_set_header X-Diagnostic-Nonce $cas_check_nonce;
    proxy_buffering off;
    proxy_read_timeout 12s;
    proxy_pass http://unix:/run/wechat-cas-check/app.sock;
}

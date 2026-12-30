"""Self-contained HTML pages for the Public AI phone verification gate."""

from __future__ import annotations

import html


BASE_CSS = """
:root {
  color-scheme: light dark;
  --bg: #0f1117;
  --card: #181b23;
  --border: #2a2f3d;
  --text: #f3f4f6;
  --muted: #9ca3af;
  --accent: #3b82f6;
  --accent-hover: #2563eb;
  --success: #10b981;
  --error: #ef4444;
}
@media (prefers-color-scheme: light) {
  :root {
    --bg: #f8fafc;
    --card: #ffffff;
    --border: #e2e8f0;
    --text: #0f172a;
    --muted: #475569;
  }
}
* { box-sizing: border-box; }
body {
  margin: 0;
  min-height: 100vh;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 1.5rem;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  background: var(--bg);
  color: var(--text);
}
.card {
  width: 100%;
  max-width: 440px;
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: 14px;
  padding: 2rem;
  box-shadow: 0 12px 32px rgba(0, 0, 0, 0.2);
}
h1 { margin: 0 0 0.5rem; font-size: 1.35rem; font-weight: 600; }
p { margin: 0 0 1rem; line-height: 1.5; color: var(--muted); font-size: 0.94rem; }
.badge {
  display: inline-block;
  font-size: 0.78rem;
  padding: 0.2rem 0.6rem;
  border-radius: 999px;
  border: 1px solid var(--border);
  color: var(--muted);
  margin-bottom: 1rem;
}
label { display: block; font-size: 0.85rem; font-weight: 500; margin-bottom: 0.35rem; }
input[type="tel"], input[type="text"] {
  width: 100%;
  padding: 0.7rem 0.85rem;
  border-radius: 8px;
  border: 1px solid var(--border);
  background: transparent;
  color: var(--text);
  font-size: 1rem;
  margin-bottom: 0.9rem;
}
button, .btn {
  display: inline-block;
  width: 100%;
  text-align: center;
  text-decoration: none;
  padding: 0.75rem 1rem;
  border-radius: 8px;
  border: none;
  background: var(--accent);
  color: #ffffff;
  font-size: 0.96rem;
  font-weight: 600;
  cursor: pointer;
}
button:hover, .btn:hover { background: var(--accent-hover); }
button:disabled { opacity: 0.55; cursor: not-allowed; }
.btn-secondary {
  margin-top: 0.6rem;
  background: transparent;
  color: var(--muted);
  border: 1px solid var(--border);
}
.btn-secondary:hover { background: rgba(148, 163, 184, 0.1); }
.msg {
  padding: 0.75rem 0.9rem;
  border-radius: 8px;
  font-size: 0.88rem;
  margin-bottom: 1rem;
  display: none;
}
.msg.show { display: block; }
.msg.error { background: rgba(239, 68, 68, 0.12); color: var(--error); border: 1px solid rgba(239, 68, 68, 0.3); }
.msg.success { background: rgba(16, 185, 129, 0.12); color: var(--success); border: 1px solid rgba(16, 185, 129, 0.3); }
.hidden { display: none; }
.turnstile-wrap { margin-bottom: 1rem; }
.privacy { margin-top: 1.25rem; font-size: 0.78rem; color: var(--muted); }
.footer-links { margin-top: 1rem; text-align: center; font-size: 0.82rem; }
.footer-links a { color: var(--muted); }
"""


def render_verified_page(email: str, chat_url: str, already_active: bool = False) -> str:
    safe_email = html.escape(email)
    safe_chat = html.escape(chat_url)
    subtitle = (
        "Your Public AI account is already active and ready to use."
        if already_active
        else "Your phone number has been verified and your Public AI account is now active."
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Account Verified — Public AI</title>
  <style>{BASE_CSS}</style>
</head>
<body>
  <main class="card">
    <div class="badge">{safe_email}</div>
    <h1>Account Verified</h1>
    <p>{subtitle}</p>
    <a class="btn" href="{safe_chat}">Continue to Public AI Chat</a>
    <div class="footer-links"><a href="/auth/logout">Sign out</a></div>
  </main>
</body>
</html>"""


def render_needs_first_login_page(email: str, chat_url: str) -> str:
    safe_email = html.escape(email)
    safe_chat = html.escape(chat_url)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Complete Activation — Public AI</title>
  <style>{BASE_CSS}</style>
</head>
<body>
  <main class="card">
    <div class="badge">{safe_email}</div>
    <h1>Phone Verified — One Last Step</h1>
    <p>Your phone verification is saved. Please sign in once on Public AI Chat so your account profile is created, then return here and click <strong>Complete Activation</strong> (no second SMS needed).</p>
    <div id="status-msg" class="msg"></div>
    <a class="btn" href="{safe_chat}" target="_blank" rel="noopener">1. Open Public AI Chat</a>
    <button id="activate-btn" class="btn btn-secondary" type="button">2. Complete Activation</button>
    <div class="footer-links"><a href="/auth/logout">Sign out</a></div>
  </main>
  <script>
    const btn = document.getElementById('activate-btn');
    const msg = document.getElementById('status-msg');
    btn.addEventListener('click', async () => {{
      btn.disabled = true;
      msg.className = 'msg';
      try {{
        const res = await fetch('/api/activate', {{ method: 'POST', credentials: 'same-origin' }});
        const data = await res.json();
        if (res.ok && data.redirect_url) {{
          window.location.href = data.redirect_url;
          return;
        }}
        msg.textContent = data.detail || 'Still waiting for your first sign-in on Public AI Chat.';
        msg.className = 'msg show error';
      }} catch (err) {{
        msg.textContent = 'Network error. Please try again.';
        msg.className = 'msg show error';
      }} finally {{
        btn.disabled = false;
      }}
    }});
  </script>
</body>
</html>"""


def render_verify_page(
    email: str,
    chat_url: str,
    turnstile_site_key: str,
    has_pending_otp: bool = False,
) -> str:
    safe_email = html.escape(email)
    safe_chat = html.escape(chat_url)
    safe_site_key = html.escape(turnstile_site_key)
    turnstile_script = (
        '<script src="https://challenges.cloudflare.com/turnstile/v0/api.js" async defer></script>'
        if safe_site_key
        else ""
    )
    turnstile_widget = (
        f'<div class="turnstile-wrap"><div class="cf-turnstile" data-sitekey="{safe_site_key}"></div></div>'
        if safe_site_key
        else ""
    )
    step1_class = "hidden" if has_pending_otp else ""
    step2_class = "" if has_pending_otp else "hidden"
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Verify Your Phone — Public AI</title>
  <style>{BASE_CSS}</style>
  {turnstile_script}
</head>
<body>
  <main class="card">
    <div class="badge">{safe_email}</div>
    <h1>Verify you're a real person</h1>
    <p>To prevent automated abuse, please complete a one-time SMS verification to activate your Public AI account.</p>

    <div id="status-msg" class="msg"></div>

    <form id="phone-form" class="{step1_class}">
      <label for="phone">Mobile phone number (with country code)</label>
      <input id="phone" name="phone" type="tel" autocomplete="tel" placeholder="+41791234567" required />
      {turnstile_widget}
      <button id="send-btn" type="submit">Send 6-digit verification code</button>
    </form>

    <form id="code-form" class="{step2_class}">
      <label for="code">6-digit SMS code</label>
      <input id="code" name="code" type="text" inputmode="numeric" pattern="[0-9]{{6}}" maxlength="6" autocomplete="one-time-code" placeholder="123456" required />
      <button id="verify-btn" type="submit">Verify &amp; Activate Account</button>
      <button id="back-btn" class="btn-secondary" type="button">Use a different phone number</button>
    </form>

    <p class="privacy">
      Privacy: Your phone number is used only to deliver this one-time code and is stored solely as a one-way cryptographic hash to prevent duplicate accounts. It is never stored in plaintext or shared.
    </p>
    <div class="footer-links">
      <a href="{safe_chat}">Back to Chat</a> &middot; <a href="/auth/logout">Sign out</a>
    </div>
  </main>

  <script>
    const phoneForm = document.getElementById('phone-form');
    const codeForm = document.getElementById('code-form');
    const sendBtn = document.getElementById('send-btn');
    const verifyBtn = document.getElementById('verify-btn');
    const backBtn = document.getElementById('back-btn');
    const msg = document.getElementById('status-msg');

    function showMsg(text, kind) {{
      msg.textContent = text;
      msg.className = 'msg show ' + kind;
    }}
    function clearMsg() {{
      msg.textContent = '';
      msg.className = 'msg';
    }}

    phoneForm.addEventListener('submit', async (e) => {{
      e.preventDefault();
      clearMsg();
      const phone = document.getElementById('phone').value.trim();
      const tsInput = document.querySelector('input[name="cf-turnstile-response"]');
      const turnstileToken = tsInput ? tsInput.value : '';

      sendBtn.disabled = true;
      try {{
        const res = await fetch('/api/send-code', {{
          method: 'POST',
          credentials: 'same-origin',
          headers: {{ 'Content-Type': 'application/json' }},
          body: JSON.stringify({{ phone, turnstile_token: turnstileToken }})
        }});
        const data = await res.json();
        if (!res.ok) {{
          showMsg(data.detail || 'Could not send verification code.', 'error');
          if (window.turnstile) {{ window.turnstile.reset(); }}
          return;
        }}
        phoneForm.classList.add('hidden');
        codeForm.classList.remove('hidden');
        document.getElementById('code').focus();
        showMsg('Verification code sent! Enter the 6-digit PIN from your SMS.', 'success');
      }} catch (err) {{
        showMsg('Network error. Please try again.', 'error');
      }} finally {{
        sendBtn.disabled = false;
      }}
    }});

    codeForm.addEventListener('submit', async (e) => {{
      e.preventDefault();
      clearMsg();
      const code = document.getElementById('code').value.trim();
      verifyBtn.disabled = true;
      try {{
        const res = await fetch('/api/verify-code', {{
          method: 'POST',
          credentials: 'same-origin',
          headers: {{ 'Content-Type': 'application/json' }},
          body: JSON.stringify({{ code }})
        }});
        const data = await res.json();
        if (!res.ok) {{
          showMsg(data.detail || 'Verification failed.', 'error');
          return;
        }}
        if (data.status === 'needs_first_login') {{
          window.location.reload();
          return;
        }}
        showMsg('Account activated! Redirecting to Public AI Chat...', 'success');
        window.location.href = data.redirect_url || '{safe_chat}';
      }} catch (err) {{
        showMsg('Network error. Please try again.', 'error');
      }} finally {{
        verifyBtn.disabled = false;
      }}
    }});

    backBtn.addEventListener('click', () => {{
      clearMsg();
      codeForm.classList.add('hidden');
      phoneForm.classList.remove('hidden');
      if (window.turnstile) {{ window.turnstile.reset(); }}
    }});
  </script>
</body>
</html>"""


def render_error_page(title: str, message: str, retry_url: str = "/") -> str:
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{html.escape(title)} — Public AI</title>
  <style>{BASE_CSS}</style>
</head>
<body>
  <main class="card">
    <h1>{html.escape(title)}</h1>
    <p>{html.escape(message)}</p>
    <a class="btn" href="{html.escape(retry_url)}">Try Again</a>
  </main>
</body>
</html>"""

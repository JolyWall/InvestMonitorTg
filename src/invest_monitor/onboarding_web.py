import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from secrets import token_urlsafe

from aiohttp import web

from .broker import BrokerError
from .invitations import InvitationRegistry

LOG = logging.getLogger(__name__)
LINK = re.compile(r"[A-Za-z0-9_-]{43}")
TOKEN = re.compile(r"[!-~]{1,4096}")
STYLES = """
:root { color-scheme: dark; font-family: system-ui, sans-serif; color: #f3f6fc;
  background: #101b2d }
body { margin: 0; padding: 2rem 1rem }
main { max-width: 32rem; margin: min(8vh, 4rem) auto; background: #17263c;
  border: 1px solid #36465f; padding: clamp(1.25rem, 5vw, 2.5rem); border-radius: 1.25rem }
p { line-height: 1.55; color: #d3deef }
input, button { box-sizing: border-box; display: block; width: 100%; padding: 0.75rem;
  margin-top: 0.65rem; border-radius: 0.55rem; font: inherit }
input { border: 1px solid #8293ac; background: #101b2d; color: #f3f6fc }
button { margin-top: 1rem; border: 0; font-weight: 650; color: #101b2d; background: #56e0bf }
button:disabled { opacity: 0.6 }
code { padding: .5rem; border-radius: .4rem; background: #101b2d; color: #56e0bf }
"""


def page(title: str, content: str, *, status: int = 200, script: str = "") -> web.Response:
    nonce = token_urlsafe(16)
    return web.Response(
        status=status,
        text=f"""<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} · Invest Monitor</title><style>{STYLES}</style></head>
<body><main><h1>{title}</h1>{content}</main><script nonce="{nonce}">{script}</script>
</body></html>""",
        content_type="text/html",
        headers={
            "Cache-Control": "no-store",
            "Referrer-Policy": "same-origin",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": (
                f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'unsafe-inline'; "
                "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
            ),
        },
    )


def onboarding_app(
    registry: InvitationRegistry,
    origin: str,
    validate_token: Callable[[str], Awaitable[None]],
) -> web.Application:
    app = web.Application(client_max_size=16_384)
    requests = asyncio.Semaphore(4)

    async def form(request: web.Request) -> web.Response:
        return page(
            "Подключить Т‑Инвестиции",
            "<p>Введите токен Т‑Инвестиций с правами только на чтение. "
            "Код подтверждения нужно будет отправить боту в Telegram.</p>"
            '<form method="post" action="/connect" autocomplete="off">'
            '<input name="link" id="link" type="hidden">'
            '<label for="token">Токен Т‑Инвестиций</label>'
            '<input id="token" name="token" type="password" maxlength="4096" required '
            'spellcheck="false" autocomplete="off">'
            '<button id="submit" disabled>Проверить токен</button></form>'
            '<p id="status" role="status">Откройте свежую ссылку из Telegram.</p>',
            script="""
const link = location.hash.slice(1);
const status = document.getElementById("status");
const button = document.getElementById("submit");
history.replaceState(null, "", "/connect");
if (/^[A-Za-z0-9_-]{43}$/.test(link)) {
    document.getElementById("link").value = link;
    status.textContent = "";
    button.disabled = false;
}
document.querySelector("form").addEventListener("submit", () => {
    button.disabled = true;
    status.textContent = "Проверяем токен…";
});
""",
        )

    async def submit(request: web.Request) -> web.Response:
        if (
            request.headers.get("Origin") != origin
            or request.content_type != "application/x-www-form-urlencoded"
        ):
            return page("Запрос отклонён", "<p>Откройте ссылку из Telegram.</p>", status=403)
        values = await request.post()
        link, token = values.get("link"), values.get("token")
        if (
            not isinstance(link, str)
            or not LINK.fullmatch(link)
            or not isinstance(token, str)
            or not TOKEN.fullmatch(token.strip())
        ):
            return page(
                "Проверьте ссылку и токен",
                "<p>Запросите новую ссылку командой <code>/connect</code>.</p>",
                status=400,
            )

        try:
            user = await registry.claim(link)
            if user is not None:
                async with asyncio.timeout(15), requests:
                    await validate_token(token.strip())
                code = await registry.stage(user, link, token.strip())
                if code is not None:
                    return page(
                        "Подтвердите в Telegram",
                        f"<p>Отправьте боту в личном чате <code>/confirm {code}</code>. "
                        "Код действует 10 минут.</p>",
                    )
        except (BrokerError, TimeoutError):
            return page(
                "Токен не удалось проверить",
                "<p>Проверьте права чтения и доступ к открытому счёту. "
                "Для повтора запросите ссылку через <code>/connect</code>.</p>",
                status=422,
            )
        except Exception as error:  # noqa: BLE001
            LOG.warning("Подключение приостановлено (%s)", type(error).__name__)
            return page(
                "Подключение временно недоступно",
                "<p>Запросите новую ссылку через <code>/connect</code> и попробуйте позже.</p>",
                status=503,
            )
        return page(
            "Ссылка недействительна",
            "<p>Запросите новую ссылку через <code>/connect</code> в Telegram.</p>",
            status=410,
        )

    app.router.add_get("/connect", form)
    app.router.add_post("/connect", submit)
    return app

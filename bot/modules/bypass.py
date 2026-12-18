from asyncio import gather
from html import escape
from re import findall

from pyrogram.enums import MessageEntityType

from .. import LOGGER
from ..helper.ext_utils.bot_utils import new_task, sync_to_async
from ..helper.ext_utils.exceptions import DirectDownloadLinkException
from ..helper.mirror_leech_utils.download_utils.direct_link_generator import (
    direct_link_generator,
    resolve_direct_server,
)
from ..helper.mirror_leech_utils.download_utils.server_selection import (
    open_server_selection,
)
from ..helper.telegram_helper.button_build import ButtonMaker
from ..helper.telegram_helper.message_utils import edit_message, send_message

_URL_RE = r"https?://[^\s<>\"']+"
_MAX_BYPASS_LINKS = 10


def _extract_urls_from_msg(msg) -> list[str]:
    if not msg:
        return []
    urls: list[str] = []
    seen: set[str] = set()

    def _add(u: str):
        u = (u or "").strip().rstrip(").,;\"'")
        if u.startswith(("http://", "https://")) and u not in seen:
            seen.add(u)
            urls.append(u)

    for text_field, ents_field in (
        ("text", "entities"),
        ("caption", "caption_entities"),
    ):
        txt = getattr(msg, text_field, None) or ""
        for u in findall(_URL_RE, txt):
            _add(u)
        for ent in getattr(msg, ents_field, None) or []:
            if getattr(ent, "type", None) == MessageEntityType.TEXT_LINK and ent.url:
                _add(ent.url)

    rm = getattr(msg, "reply_markup", None)
    if rm and getattr(rm, "inline_keyboard", None):
        for row in rm.inline_keyboard:
            for btn in row:
                if getattr(btn, "url", None):
                    _add(btn.url)

    return urls


def _format_link_line(label: str, url: str, compact: bool = False) -> str:
    safe_label = escape(label)
    safe_url = escape(url)
    if compact or len(url) > 260:
        return f'✅ <b>{safe_label}:</b> <a href="{safe_url}">Direct Link</a>'
    return f"✅ <b>{safe_label}:</b>\n<code>{safe_url}</code>"


async def _resolve_single_url(message, url: str):
    """Resolve one URL and return ``(lines, buttons_list)``."""
    buttons = []
    try:
        res = await sync_to_async(direct_link_generator, url, collect_servers=True)
    except DirectDownloadLinkException as e:
        err = str(e).removeprefix("ERROR:").strip()
        return [f"❌ <code>{escape(url[:80])}</code>\n<i>{escape(err)}</i>"], buttons
    except Exception as e:
        LOGGER.error(f"Bypass error for {url}: {e}", exc_info=True)
        return [f"❌ <code>{escape(url[:80])}</code>\n<i>{escape(str(e))}</i>"], buttons

    if isinstance(res, dict) and res.get("_server_select"):
        source = res.get("source") or "Direct Link"
        title = res.get("title") or "File"
        options = res.get("options") or []

        if source == "TeraBox (PixelDrop)":
            selected_idx, is_cancelled = await open_server_selection(message, res)
            if is_cancelled:
                return ["❌ <i>Selection cancelled.</i>"], buttons
            try:
                resolved = await sync_to_async(resolve_direct_server, res, selected_idx)
            except Exception as e:
                err = str(e).removeprefix("ERROR:").strip()
                return [f"❌ <b>{escape(source)}:</b> <i>{escape(err)}</i>"], buttons
            chosen_label = (
                options[selected_idx]["label"]
                if selected_idx is not None and 0 <= selected_idx < len(options)
                else "Direct Link"
            )
            buttons.append((chosen_label, resolved))
            return [
                f"🔗 <b>{escape(source)}</b> — <code>{escape(title[:100])}</code>",
                _format_link_line(chosen_label, resolved),
            ], buttons

        results = await gather(
            *[
                sync_to_async(resolve_direct_server, res, idx)
                for idx in range(len(options))
            ],
            return_exceptions=True,
        )
        lines = [f"🔗 <b>{escape(source)}</b> — <code>{escape(title[:100])}</code>"]
        compact = len(options) > 2
        for opt, item in zip(options, results):
            lbl = opt.get("label") or "Server"
            if isinstance(item, Exception):
                err = str(item).removeprefix("ERROR:").strip()
                lines.append(f"❌ <b>{escape(lbl)}:</b> <i>{escape(err)}</i>")
            elif isinstance(item, tuple):
                durl = item[0]
                lines.append(_format_link_line(lbl, durl, compact=compact))
                buttons.append((lbl, durl))
            elif isinstance(item, str) and item:
                lines.append(_format_link_line(lbl, item, compact=compact))
                buttons.append((lbl, item))
        return lines, buttons

    if isinstance(res, dict) and res.get("contents"):
        title = res.get("title") or "Folder"
        contents = res["contents"]
        lines = [f"📁 <b>{escape(str(title)[:100])}</b> ({len(contents)} files)"]
        for idx, item in enumerate(contents[:15], start=1):
            fname = item.get("filename") or f"File {idx}"
            durl = item.get("url") or ""
            if durl:
                lines.append(
                    f'<b>{idx}.</b> {escape(fname[:60])} — <a href="{escape(durl)}">Download</a>'
                )
        if len(contents) > 15:
            lines.append(f"<i>…and {len(contents) - 15} more files</i>")
        return lines, buttons

    if isinstance(res, tuple):
        durl, headers = res[0], res[1] if len(res) > 1 else ""
        buttons.append(("Download", durl))
        lines = [_format_link_line("Direct Link", durl)]
        if headers:
            lines.append("<i>Note: requires session headers/cookies from bot.</i>")
        return lines, buttons

    if isinstance(res, str) and res:
        buttons.append(("Download", res))
        return [_format_link_line("Direct Link", res)], buttons

    return [f"❌ Could not bypass <code>{escape(url[:80])}</code>"], buttons


@new_task
async def bypass_links(client, message):
    is_slash_cmd = (message.text or message.caption or "").lstrip().startswith("/")
    urls = _extract_urls_from_msg(message)
    if not urls and message.reply_to_message:
        urls = _extract_urls_from_msg(message.reply_to_message)

    if not urls:
        if is_slash_cmd:
            await send_message(
                message,
                "Send <code>/bypass &lt;link&gt;</code> or <code>b &lt;link&gt;</code> (or reply to a message with links).",
            )
        return

    urls = urls[:_MAX_BYPASS_LINKS]
    status_msg = await send_message(
        message, f"🔎 <b>Bypassing {len(urls)} link(s)…</b>"
    )

    all_lines = []
    btn_maker = ButtonMaker()
    btn_count = 0

    for idx, url in enumerate(urls, start=1):
        lines, btns = await _resolve_single_url(message, url)
        if len(urls) > 1:
            all_lines.append(f"<b>[{idx}]</b> " + "\n".join(lines))
        else:
            all_lines.extend(lines)
        for lbl, target in btns:
            if btn_count < 16:
                btn_maker.url_button(lbl[:32], target)
                btn_count += 1

    output = "\n\n".join(all_lines)
    if len(output) > 3900:
        output = output[:3880] + "\n…"

    markup = btn_maker.build_menu(2) if btn_count else None
    await edit_message(status_msg, output, markup)

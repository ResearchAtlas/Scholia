"""The interface language, and the few texts the backend writes for people.

API errors carry a stable code that the interface translates from its own
catalogs. The texts here are the ones the backend writes itself, with English
and Simplified Chinese templates using {name} placeholders.
"""

import re

LANGUAGES = ("en", "zh-CN")

TEMPLATES = {
    "en": {
        "disclosure.heading": "Statement on the use of AI tools",
        "import.report": "{imported} of {total} references imported",
        "export.untitled": "Untitled conversation",
        "export.researcher": "Researcher",
        "export.other_conversation": "From another conversation",
        "export.no_answer": "No answer: {status}",
        "export.cut": "This answer stopped at the model's output limit, so it may be incomplete.",
        "export.note": "Note for Scholia: {text}",
        "export.note_pending": "Note for Scholia, not read yet: {text}",
        "export.asked": "Scholia asked ({kind}). The answer: {answer}",
        "export.asked_unanswered": "Scholia asked ({kind}), and it was not answered.",
        "export.sources": "Sources",
        "export.page": "page {page}",
        "export.waiting": "Waiting to send",
        "export.status.succeeded": "Done",
        "export.status.failed": "Failed",
        "export.status.cancelled": "Cancelled",
        "export.status.interrupted": "Interrupted",
        # Asked before quitting while work runs (backend/desktop.py, quit_question): .one for one, .other for several
        "quit.heading": "Quit Scholia?",
        "quit.turns.one": "An answer in progress will be cut off. You can continue it later.",
        "quit.turns.other": "{count} answers in progress will be cut off. You can continue them later.",
        "quit.background.one": "A background run will stop. Scholia takes up what it can the next time it opens.",
        "quit.background.other":
            "{count} background runs will stop. Scholia takes up what it can the next time it opens.",
        "quit.archives.one": "A backup or export being written may not be finished.",
        "quit.archives.other": "{count} backups or exports being written may not be finished.",
        "quit.confirm": "Quit",
        "quit.cancel": "Cancel",
    },
    "zh-CN": {
        "disclosure.heading": "人工智能工具使用声明",
        "import.report": "已导入 {imported} 条参考文献，共 {total} 条",
        "export.untitled": "未命名对话",
        "export.researcher": "研究者",
        "export.other_conversation": "来自另一个对话",
        "export.no_answer": "没有回答：{status}",
        "export.cut": "这个回答在模型的输出上限处停止，可能不完整。",
        "export.note": "给 Scholia 的提示：{text}",
        "export.note_pending": "给 Scholia 的提示（尚未读到）：{text}",
        "export.asked": "Scholia 提出了一个问题（{kind}）。回答：{answer}",
        "export.asked_unanswered": "Scholia 提出了一个问题（{kind}），没有得到回答。",
        "export.sources": "来源",
        "export.page": "第 {page} 页",
        "export.waiting": "等待发送",
        "export.status.succeeded": "已完成",
        "export.status.failed": "失败",
        "export.status.cancelled": "已取消",
        "export.status.interrupted": "已中断",
        "quit.heading": "要退出 Scholia 吗？",
        "quit.turns.one": "进行中的回答会被中断，之后可以继续。",
        "quit.turns.other": "{count} 个进行中的回答会被中断，之后可以继续。",
        "quit.background.one": "一项后台任务会停止。下次打开 Scholia 时，能接着做的会接着做。",
        "quit.background.other": "{count} 项后台任务会停止。下次打开 Scholia 时，能接着做的会接着做。",
        "quit.archives.one": "正在写入的备份或导出可能无法完成。",
        "quit.archives.other": "{count} 个正在写入的备份或导出可能无法完成。",
        "quit.confirm": "退出",
        "quit.cancel": "取消",
    },
}


def resolve_language(setting: str, system_locale: str | None) -> str:
    """The `[ui] language` setting as "en" or "zh-CN".

    "system" follows the OS locale: any Chinese locale maps to zh-CN and every
    other locale to English.
    """
    if setting in LANGUAGES:
        return setting
    return "zh-CN" if re.match(r"zh(?:[-_]|$)", system_locale or "", re.IGNORECASE) else "en"


def render(key: str, language: str, **params) -> str:
    """The template for the language, or the English one when it has none."""
    templates = TEMPLATES.get(language, {})
    template = templates[key] if key in templates else TEMPLATES["en"][key]
    return template.format(**params)

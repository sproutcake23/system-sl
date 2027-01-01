# SL — The SYSTEM

> _"Arise, Player."_

SL is a personal progression system inspired by Solo Leveling. You define your daily quests, and the SYSTEM keeps you on track from your desktop.

## Preview

<table>
  <tr>
    <td align="center"><picture><source media="(prefers-color-scheme: light)" srcset="https://github.com/sproutcake23/System-SL/blob/main/src/system_sl/assets/main-dark.gif?raw=true"><img src="https://github.com/sproutcake23/System-SL/blob/main/src/system_sl/assets/main.gif?raw=true" width="240" alt="Main menu"></picture><br/><em>Main menu</em></td>
    <td align="center"><picture><source media="(prefers-color-scheme: light)" srcset="https://github.com/sproutcake23/System-SL/blob/main/src/system_sl/assets/tasks-dark.gif?raw=true"><img src="https://github.com/sproutcake23/System-SL/blob/main/src/system_sl/assets/tasks.gif?raw=true" width="240" alt="Task manager"></picture><br/><em>Task manager</em></td>
  </tr>
  <tr>
    <td align="center"><picture><source media="(prefers-color-scheme: light)" srcset="https://github.com/sproutcake23/System-SL/blob/main/src/system_sl/assets/chat-dark.gif?raw=true"><img src="https://github.com/sproutcake23/System-SL/blob/main/src/system_sl/assets/chat.gif?raw=true" width="240" alt="Chat"></picture><br/><em>Chat</em></td>
    <td align="center"><picture><source media="(prefers-color-scheme: light)" srcset="https://github.com/sproutcake23/System-SL/blob/main/src/system_sl/assets/notification-dark.gif?raw=true"><img src="https://github.com/sproutcake23/System-SL/blob/main/src/system_sl/assets/notification.gif?raw=true" width="240" alt="System notification"></picture><br/><em>System notification</em></td>
    <td align="center"><picture><source media="(prefers-color-scheme: light)" srcset="https://github.com/sproutcake23/System-SL/blob/main/src/system_sl/assets/settings-dark.gif?raw=true"><img src="https://github.com/sproutcake23/System-SL/blob/main/src/system_sl/assets/settings.gif?raw=true" width="240" alt="Settings window"></picture><br/><em>Settings</em></td>
  </tr>
</table>

## Features

- **Task Management** — Add, edit, complete, and drag to reorder quests with deadlines. Your reordering is saved and applied to the ranking.
- **Priority Engine** — Context-aware scoring (PRESSURE / GROWTH / RECOVERY) of what to work on next.
- **NLP Vectorizer** — `all-MiniLM-L6-v2` persona vectors built from your responses and task history, with temporal decay.
- **AI Chatbot** — Talk to the System, an AI mentor with task-aware tools, streaming replies, and live markdown. It asks before adding a quest you didn't explicitly request.
- **Your Choice of Model** — Google Gemini, Ollama, LM Studio, OpenRouter, Groq, Together AI, or any OpenAI-compatible endpoint. Switch models from the chat panel.
- **Document Attachments** — Attach or drag in a PDF, DOCX, HTML, or text file and review the tasks found in it before they're added. Scanned PDFs are read with OCR.
- **Google Tasks Sync** — Import your Google Tasks as quests. Opt-in from Settings.
- **Desktop Reminders** — Toast popups drawn by the app in the System's style (not OS-native notifications), with custom notification sounds.
- **Daily Intel** — A personalized daily briefing from trusted technology and industry feeds, organized by your persona, active quests, and general discovery. Includes AI or local summaries, feedback controls, and offline caching.
- **Background Reminder** — An hourly notifier that keeps you on track, with its own on/off switch.
- **Cross-Platform Autostart** — Register the notifier on Linux, Windows, or macOS.
- **Themes** — Follow the system’s light/dark appearance, choose Light, pick a darker near-black Dark palette, or generate colors from your wallpaper.
- **Tabbed Settings and Collapsible Sidebar** — All options live in one Settings window, and `Ctrl+Shift+S` shrinks the sidebar to a rail of icons.
- **System Tray** — Optionally keep the app running in the tray when you close the window.
- **Auto Update** — Optionally install new releases at launch, verified against signed SHA-256 checksums.
- **Secure Key Storage** — API keys and Google tokens are kept in your system keyring, or an encrypted file if none is available.

## Quick Start

Requirements: Python >= 3.11 and < 3.14, and [uv](https://github.com/astral-sh/uv).

```bash
git clone https://github.com/sproutcake23/System-SL.git
cd System-SL
uv sync
```

Launch the desktop app:

```bash
uv run system-sl
```

Run the background notifier:

```bash
uv run system-sl --bg
```

Build a standalone executable:

```bash
uv run build-sl
```

## Other pages

- [Installation](Installation)
- [Features](Features)
- [Daily Intel](Daily-Intel)
- [Web Search](Web-Search)
- [Google Tasks Sync](Google-Tasks-Sync)
- [Command-Line Flags](Command-Line-Flags)
- [Background Service](Background-Service)
- [ActivityWatch Tracking](ActivityWatch)
- [Building and Releasing](Building-and-Releasing)

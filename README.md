# Antigravity GUI Bot

A Python GUI agent that **sees the screen and acts on it**: it captures screenshots, parses the UI (via a local OmniParser vision server), and performs OS actions (cursor/keyboard) to complete a goal you give it in plain English.

> ðŸ›‘ **Safety:** Slam the mouse into any screen corner (PyAutoGUI failsafe) or press `Ctrl+C` to stop the bot instantly.

## âœ¨ How It Works

- `core/loop_manager.py` â€” agent loop orchestration
- `tools/screen_capture.py` â€” screenshot capture (mss)
- `tools/vision_parser.py` â€” UI element detection via OmniParser server
- `tools/os_executor.py` â€” physical cursor/keyboard control (pyautogui)
- `prompts/system_prompt.md` â€” the agent's system prompt

## ðŸ› ï¸ Tech Stack

- Python 3.10+
- google-antigravity (agent orchestration), mss, Pillow, pyautogui, requests, python-dotenv

## ðŸš€ Setup Guide

### Prerequisites

- Python 3.10+
- A running local **OmniParser** server for vision parsing (the transport the bot talks to â€” see `tools/vision_parser.py`)
- API keys as needed by the Antigravity runtime, in a `.env` file

### Run locally

```powershell
git clone https://github.com/bhnandan313-pixel/bot-.git
cd bot-\antigravity-gui-bot
python -m venv venv
venv\Scripts\activate        # Windows; on macOS/Linux: source venv/bin/activate
pip install -r requirements.txt
```

Create a `.env` in `antigravity-gui-bot/` with your API keys (see `.env.example` if present), then run:

```powershell
# Normal run with a goal
python main.py --goal "Open Notepad and click the File menu"

# Safe preview â€” no real mouse/keyboard actions
python main.py --goal "Open Notepad and click the File menu" --backend mock --dry-run
```

## ðŸ“ Project Structure

```
antigravity-gui-bot/
â”œâ”€â”€ main.py                   # Entry point (--goal, --backend, --dry-run)
â”œâ”€â”€ core/loop_manager.py      # Agent loop
â”œâ”€â”€ tools/                    # screen_capture, vision_parser, os_executor
â”œâ”€â”€ prompts/system_prompt.md
â””â”€â”€ requirements.txt
```

---

*Made by [Nandan B H](https://github.com/bhnandan313-pixel)*

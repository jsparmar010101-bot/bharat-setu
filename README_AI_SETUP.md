# Bharat Setu — upgraded

## New features
- News cards now support RSS images, title, summary, date and source badge.
- Search page now has a Bharat Setu AI answer section.
- AI receives context from the existing Wikipedia, DuckDuckGo and Google News searches.
- Related news is shown as image cards.
- Responsive modern UI for desktop and mobile.
- API key stays on the Flask server and is never placed in HTML/JavaScript.

## Install

```powershell
python -m pip install -r requirements.txt
```

Set the OpenAI API key in PowerShell:

```powershell
setx OPENAI_API_KEY "YOUR_API_KEY"
setx OPENAI_MODEL "gpt-5.6"
```

Close and reopen PowerShell after `setx`.

Run:

```powershell
python app.py
```

Open:

http://127.0.0.1:5000

## Important
Do not put your OpenAI API key inside `index.html`, `search.html`, JavaScript, CSS, or any public GitHub repository.

The AI answer uses retrieved public search/news context. It should not be treated as a replacement for checking the original source links for important or current information.

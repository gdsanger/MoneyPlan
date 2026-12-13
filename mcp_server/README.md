# MCP-Server für MoneyPlan

Stellt MoneyPlan-Daten (Buchungen, Zeiterfassung, Serienbuchungen) über das
[Model Context Protocol](https://modelcontextprotocol.io) bereit, sodass
KI-Agenten (Claude, OpenAI, ...) direkt damit arbeiten können.

- **Transport:** Streamable HTTP (`/mcp`), kein stdio, kein SSH.
- **Auth:** OAuth 2.1 nach der MCP-Autorisierungsspezifikation. MoneyPlan ist
  selbst der Authorization Server (django-oauth-toolkit); angemeldet wird mit dem
  normalen MoneyPlan-Login. Der MCP-Endpunkt akzeptiert nur
  `Authorization: Bearer <access_token>` (Scope `mcp`).
- **Prozess:** kein eigener Dienst — `config/asgi.py` routet `/mcp` und
  `/mcp/...` an den MCP-Server und alles andere an Django; beides läuft im
  selben Gunicorn-Prozess mit Uvicorn-Workern. Stateless HTTP mit JSON-Antworten.

## Tools

| Tool | Zweck |
|---|---|
| `create_booking` | Neue Buchung anlegen (geplant oder gebucht), optional mit `tags` |
| `list_planned_bookings` | Nur geplante Buchungen lesen (nie gebuchte), filterbar nach `tag`/`tag_kind` |
| `list_due_bookings` | Fällige (`due_soon`) und überfällige (`overdue`) geplante Buchungen lesen, filterbar nach `tag`/`tag_kind` |
| `list_categories` | Kategorien auflisten (zur Namens-Auflösung) |
| `list_clients` | Kunden auflisten (zur Namens-Auflösung) |
| `list_tags` | Tags auflisten inkl. Dimension (`kind`) und Farbe (zur Namens-Auflösung) |
| `set_booking_tags` / `set_time_entry_tags` | Tag-Zuordnung einer Buchung/eines Zeiteintrags nachträglich ersetzen |
| `list_time_entries` / `create_time_entry` / `update_time_entry` | Zeiterfassung lesen/anlegen/ändern, `create_time_entry` optional mit `tags`, `list_time_entries` filterbar nach `tag`/`tag_kind` |
| `list_recurring_series` / `create_recurring_series` | Serienbuchungen lesen/neu anlegen |
| `extend_recurring_series` | Bestehende Serie bis zu einem Enddatum verlängern |
| `add_booking_attachment` | Beleg (Base64, nur kleine Dateien) an eine Buchung anhängen |
| `list_booking_attachments` | Anhänge einer Buchung auflisten |
| `delete_booking_attachment` | Anhang löschen |
| `list_series_attachments` | Anhänge einer Serie auflisten |
| `create_expense_claim` | Offene Auslage mit Beleg (PDF/JPG/PNG/WEBP, Base64, bis `MAX_UPLOAD_SIZE_MB`) in einem Schritt anlegen; derselbe Beleg mit gleichem Datum und Betrag wird abgelehnt |
| `add_expense_claim_attachment` | Weiteren Beleg an eine offene Auslage hängen |
| `list_expense_claims` | Auslagen lesen, filterbar nach Status und Datum |

Auslagen: Einreichen (PDF, Mail an den Empfänger) und „erstattet“ bleiben
bewusst im UI. Die Auslagen-Werkzeuge tragen MCP-Annotationen
(`readOnlyHint`), damit Clients wie Jeeves sie richtig einstufen können.

Kategorien und Kunden werden einheitlich per eindeutigem **Namen**
referenziert (nicht per ID) — beide Felder sind in der Datenbank `unique`.
Ist ein Name unbekannt, listet die Fehlermeldung die verfügbaren Namen auf.

Tags sind nur *innerhalb ihrer Dimension* (`kind`, z.B. `projekt`/`kunde`/
`kostenstelle`/`sonstiges`) eindeutig benannt. Ein Tag-Name wird deshalb per
Namen aufgelöst, solange er in genau einer Dimension vorkommt — kommt derselbe
Name in mehreren Dimensionen vor, verlangt die Fehlermeldung die Tag-ID (aus
`list_tags`) statt des Namens. Tags werden ausschließlich im UI angelegt und
gepflegt; die MCP-Tools ordnen nur bestehende Tags zu.

## Einrichtung

1. **Migrationen** ausführen (legt die OAuth-Tabellen an): `python manage.py migrate`.

   Optionale Umgebungsvariablen (siehe `config/settings.py`):
   - `MCP_OAUTH_ISSUER` (Default `https://mp.angerlabs.de`, lokal z. B. `http://localhost:8000`)
   - `MCP_RESOURCE_URL` (Default `<issuer>/mcp`)
   - `MCP_REQUIRE_HTTPS` (Default: `True` außer bei `DEBUG=True`)
   - `MCP_ACCESS_TOKEN` — für `/mcp` **nicht** nötig; nur für die Token-API
     (siehe unten) als statischer Token für curl-Uploads.

   Erlaubte Redirect-URIs für die Client-Registrierung: Setting
   `MCP_OAUTH_ALLOWED_REDIRECT_URIS` (Default: Claude
   `https://claude.ai/api/mcp/auth_callback` und Jeeves
   `https://jeeves.angerlabs.de/verbindungen/oauth/callback/`; Loopback
   `http://localhost|127.0.0.1[:port]/callback` ist immer erlaubt). Weitere ohne
   Codeänderung über die Umgebungsvariable `MCP_OAUTH_EXTRA_REDIRECT_URIS`
   (kommagetrennt). Eine nicht erlaubte URI lehnt `/oauth/register/` mit HTTP 400
   `invalid_redirect_uri` ab.

   Der DNS-Rebinding-Schutz akzeptiert nur Hosts aus `settings.ALLOWED_HOSTS`
   (mit und ohne Port).

2. **Starten (Produktion):** ein Prozess für Web-Oberfläche und MCP:

   ```bash
   source venv/bin/activate
   gunicorn config.asgi:application -k uvicorn_worker.UvicornWorker
   ```

   **Lokale Entwicklung:** `python manage.py runserver` (WSGI) liefert `/mcp`
   nicht aus. Stattdessen:

   ```bash
   MCP_REQUIRE_HTTPS=False MCP_OAUTH_ISSUER=http://localhost:8000 \
       uvicorn config.asgi:application --reload --port 8000
   ```

3. **Reverse-Proxy:** `/mcp`, `/oauth/…` und `/.well-known/…` werden wie jede
   andere URL an Gunicorn weitergereicht (`X-Forwarded-Proto: https` setzen).

4. **Aufräumen:** abgelaufene Tokens täglich per Cron entfernen:

   ```bash
   30 3 * * * /path/to/venv/bin/python /path/to/MoneyPlan/manage.py cleartokens
   ```

## Verbinden

- **claude.ai / Claude Desktop:** Einstellungen → Connectors → "Add custom
  connector", nur die URL `https://mp.angerlabs.de/mcp` eintragen (kein Token).
  Beim Verbinden registriert sich Claude automatisch (Dynamic Client Registration),
  leitet zur MoneyPlan-Anmeldung weiter; dort mit dem MoneyPlan-Login anmelden
  und den Zugriff auf der Zustimmungsseite mit „Zulassen“ bestätigen.
- **Claude Code:**

  ```bash
  claude mcp add --transport http moneyplan https://mp.angerlabs.de/mcp
  ```

  Der OAuth-Login läuft über den Browser (Loopback-Redirect auf beliebigem Port).

Access-Tokens gelten 1 Stunde, Refresh-Tokens 30 Tage und werden bei jedem
Refresh rotiert.

## Widerruf

Im Django-Admin (`/admin/`) unter „Django OAuth Toolkit“: die **Application**
des Connectors löschen (entfernt auch dessen Tokens) oder einzelne
**Access tokens / Refresh tokens** löschen. Danach muss der Client neu verbinden.

## Token-API für Anhänge

`POST /api/bookings/<id>/attachment/` (multipart, Feld `file`) akzeptiert nur
den `Authorization`-Header (kein `?token=`): entweder einen gültigen
OAuth-Access-Token mit Scope `mcp` oder den statischen `MCP_ACCESS_TOKEN`:

```bash
curl -F "file=@rechnung.pdf" -H "Authorization: Bearer <token>" \
    https://mp.angerlabs.de/api/bookings/<id>/attachment/
```

## Tests

```bash
python manage.py test mcp_server
```

Deckt Happy-Path und Fehlerfälle je Tool sowie Auth (fehlender/ungültiger/abgelaufener Token, falscher Scope, Query-String
abgelehnt, HTTPS-Pflicht) sowie den OAuth-Flow (`test_oauth.py`: Metadaten,
Registrierung, Code-Flow mit PKCE, Refresh-Rotation) ab.

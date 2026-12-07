# MCP-Server für MoneyPlan

Stellt MoneyPlan-Daten (Buchungen, Zeiterfassung, Serienbuchungen) über das
[Model Context Protocol](https://modelcontextprotocol.io) bereit, sodass
KI-Agenten (Claude, OpenAI, ...) direkt damit arbeiten können.

- **Transport:** Streamable HTTP (`/mcp`), kein stdio, kein SSH.
- **Auth:** statischer Token, per `?token=...` (Query-String) **oder**
  `Authorization: Bearer ...`-Header.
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

1. **Token erzeugen** und in der Umgebung (`.env` bzw. Systemd-Unit) setzen:

   ```bash
   python -c "import secrets; print(secrets.token_urlsafe(32))"
   export MCP_ACCESS_TOKEN="<erzeugter-token>"
   ```

   Weitere Umgebungsvariablen (optional, siehe `config/settings.py`):
   - `MCP_REQUIRE_HTTPS` (Default: `True` außer bei `DEBUG=True`)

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
   MCP_REQUIRE_HTTPS=False uvicorn config.asgi:application --reload --port 8000
   ```

3. **Reverse-Proxy:** `/mcp` wird wie jede andere URL an Gunicorn weitergereicht.
   Da der Token noch im Query-String stehen kann, darf der Proxy für `/mcp`
   keine Query-Strings loggen.

4. **Als Custom Connector in Claude Desktop registrieren:**
   - Einstellungen → Connectors → "Add custom connector"
   - URL: `https://mp.angerlabs.de/mcp?token=<dein-token>`

   Für Clients, die einen `Authorization`-Header setzen können (Claude Code,
   `mcp-remote`-Bridge, eigene Skripte), kann der Token stattdessen als
   `Authorization: Bearer <dein-token>`-Header übergeben werden — das ist der
   bevorzugte Weg, da der Token dann nicht im Query-String/Server-Log auftaucht.

## Token-Rotation

Der Token ist rein konfigurationsbasiert (kein Hardcoding). Rotieren: neuen
Token erzeugen, `MCP_ACCESS_TOKEN` in der Umgebung aktualisieren, Prozess neu
starten, Connector-URL im Client anpassen.

## Tests

```bash
python manage.py test mcp_server
```

Deckt Happy-Path und Fehlerfälle je Tool sowie Auth (gültiger/ungültiger/
fehlender Token, Header vs. Query-String, HTTPS-Pflicht) ab.

"""What Pisa's own app shows (the build 64+ layout), so Pisa can answer about its screens and buttons.
Pisa's own words about Pisa's own app: never outside text. Pure: no I/O.

The app sends its screen map with each run (`forwardedProps.pisa.app`, `pisa.domain.app_map`): `app_help`
answers from it, as untrusted data; `HELP` is the fallback, for an app that sends none. Kept short on purpose:
the tool returns it only when their words ask about the screen (`asks`).
"""

from pisa.domain import app_map as app_map_rules

HELP = {
    "it-IT": (
        "L'app di pisa ha tre schede, in basso: pisa, Oggi e Impostazioni. Non c'è un menu laterale.\n"
        "- pisa: la conversazione. Le sue frasi a destra nei fumetti, quelle di pisa come testo; dentro "
        "compaiono i posti, le schede e le richieste di conferma. In basso il campo «Scrivi a pisa» per "
        "scrivere, e l'ovale per parlare: toccalo e parla, pisa risponde a voce; il suo colore segue pisa "
        "(ascolta, pensa, parla).\n"
        "- Oggi: il riepilogo della giornata (quello che resta da fare oggi, aggiornato quando chiudi o "
        "aggiungi un'attività), il piano e le attività.\n"
        "- Impostazioni: le sezioni dell'app, tra cui Memoria (cosa pisa ricorda di te) e AI e privacy "
        "(i modelli, il consenso, i dati).\n"
        "- La richiesta di conferma (Approva / Rifiuta): quando pisa vuole fare qualcosa fuori da pisa (un "
        "evento, una mail) o cambiare un'impostazione aspetta il tuo sì lì o a voce; alcune chiedono "
        "un sì firmato in pisa; scade dopo 10 minuti.\n"
        "- «Fatto» con Annulla compare dopo una modifica di pisa, per annullarla."
    ),
    "en-US": (
        "pisa's app has three tabs, at the bottom: pisa, Today (Oggi) and Settings (Impostazioni). There is "
        "no side menu.\n"
        "- pisa: the conversation. Their words on the right in bubbles, pisa's as text; places, sheets and "
        "approval requests show up inside it. At the bottom, the «Message pisa» field to type, and the oval "
        "to talk: tap it and speak, pisa answers by voice; its colour follows pisa (listening, thinking, "
        "speaking).\n"
        "- Today: the day's riepilogo (what is left to do today, updated when a task is closed or added), "
        "the plan and the tasks.\n"
        "- Settings: the app's sections, among them Memory (what pisa remembers about them) and AI and "
        "privacy (the models, the consent, the data).\n"
        "- The approval request (Approve / Reject): when pisa wants to do something outside pisa (an event, "
        "an email) or change a setting it waits for their yes there or by voice; some need a signed yes in "
        "pisa; it expires after 10 minutes.\n"
        "- «Done» with Undo shows after a change pisa made, to undo it."
    ),
}


def text(lang: str) -> str:
    """Pisa's own description of the build 64+ app: the fallback when the app sent no screen map."""
    return HELP.get(lang, HELP["en-US"])


def from_map(app: app_map_rules.AppMap) -> str:
    """The app's own map as the lines of `app_help`'s data block (the caller marks it untrusted)."""
    return app_map_rules.lines(app)

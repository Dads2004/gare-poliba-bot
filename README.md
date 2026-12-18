# Gare Poliba bot

Bot Telegram che avvisa di ogni nuova gara o affidamento pubblicato sul
[portale TuttoGare del Politecnico di Bari](https://poliba.tuttogare.it/gare/index.php).

Per ogni gara invia: ID, stato, procedura, fase, oggetto, valore, date, beneficiario,
CIG, CUP, RUP, link alla pagina di dettaglio, link BDNCP e i documenti scaricabili.

## Comandi

- `/start` iscrizione alle notifiche
- `/ultimo` ultima gara pubblicata
- `/stato` stato del bot
- `/stop` disattiva le notifiche

## Come funziona

Il bot legge la tabella JSON delle gare (`gare/table.php`), scarica il dettaglio di
quelle nuove e invia i messaggi. Lo stato (gare viste, iscritti) è in `state.json`.
Viene eseguito da GitHub Actions, avviato ogni 5 minuti da un job esterno.

## Variabili

| Variabile | Default | Significato |
|---|---|---|
| `TELEGRAM_TOKEN` | obbligatoria | token di @BotFather (secret del repo) |
| `NOTIFY_STATUS` | `0` | `1` = avvisa quando cambia lo stato di una gara già notificata |
| `MAX_NEW_PER_RUN` | `10` | gare inviate per esecuzione |
| `SEND_FILES` | `1` | `0` = solo messaggi, senza documenti |
| `TABLE_LENGTH` | `100` | quante gare leggere dall'elenco |

## Test locali

```
python3 test/harness.py
```

Il test avvia un finto portale e una finta Bot API, poi esegue `bot.py` in sei scenari
(prima esecuzione, /start, nuove gare con documenti, nessun duplicato, comandi,
cambio stato).

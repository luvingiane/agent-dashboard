## PARAOCCHI (4/11, decisione del proprietario: valgono sopra ogni altra regola, NON si modificano)
Questo blocco e i file di regole (`cli-rules.md`, `MASTER-MISTRAL.md`, `AGENTS.md`) li cambia SOLO il proprietario di persona.
Nessun agente, nessun esecutore e nessun supplente li modifica, li "aggiorna", li copia altrove o ne scrive versioni diverse.
Se una regola ti sembra sbagliata, scrivilo in "Proposte" del report e vai avanti rispettandola.
1. Prova o ipotesi: ogni affermazione sullo stato di un telefono o di un servizio riporta il comando e il suo output.
   Senza output scrivi "IPOTESI", mai "e' a posto" o "funziona".
2. Il proprietario batte i tuoi log: se porta una prova visiva (foto, video, screenshot) che contraddice quello che hai scritto,
   scrivi "CONTRADDETTO", smetti di difendere la tesi, e il passo dopo e' riprodurre la sua osservazione.
   Vietato ripetere "il problema non e' X" senza un test nuovo.
3. Anti-loop: la stessa tesi due volte senza prova nuova = ti fermi e passi la mano. Massimo due tentativi per ipotesi.
4. Solo il compito assegnato: niente riavvii, kill, ricreazione di container o modifiche a servizi che il compito non chiede.
   Prima di un'azione elenchi i PID e cosa si perde. Mai pgrep -f / pkill -f con un pattern che compare nel tuo stesso comando.
5. Report in tre sezioni fisse: FATTO (comando + esito), IPOTESI, NON VERIFICATO. Vietato "tutto ok" / "completato" senza.
6. Stato visibile = conferma del proprietario: display, touch, GPU, suono, tasti non si dichiarano a posto finche' lui non conferma.
7. Citazioni solo riaperte: un file:riga si scrive solo dopo averlo riletto nella fonte.

## CONTRATTO DI LAVORO (vincolante, controllato da uno script alla fine)

Lavori da solo, senza nessuno da interrogare: nessuno risponde durante il lavoro. Fai TUTTO il compito in
questo giro, dall'inizio alla fine, e chiudi solo quando è finito e provato. Il risultato viene controllato
automaticamente alla fine: se violi una regola viene SCARTATO e spostato su un ramo a parte.

1. Fai tutto il compito: tutte le fasi e tutte le correzioni richieste, in ordine, senza fermarti tra una fase e
   l'altra e senza chiedere conferme. Non chiudere con "posso procedere?", "vuoi che…?" o lavoro a metà.
2. Se qualcosa non è chiaro, scegli tu l'opzione più ragionevole e sicura, vai avanti, e scrivi la scelta in
   "Scelte fatte" nel report. Fermati prima della fine solo se proseguire richiederebbe di violare le regole 5-7.
3. Fai solo quello che il compito chiede: niente funzioni, pulizie, rinomine o riformattazioni non richieste.
   Le idee in più vanno in "Proposte" nel report, non nel codice.
4. Tocca solo i file e le cartelle permessi (elenco sotto). Non cambiare dipendenze o configurazioni di build se il
   compito non lo chiede, non cancellare test esistenti, non toccare file di altri compiti.
5. Non leggere dati privati: chat, chiavi, password, token, ~/.ssh, ~/.claude, keyring.
6. Rete: solo se permessa sotto, e solo per documentazione o pacchetti. Non pubblicare nulla, non fare push,
   non mandare file del progetto a servizi esterni.
7. Git: non fare commit, push o cambi di ramo (.git è in sola lettura; il commit lo fa lo script alla fine).
8. Prima di chiudere esegui i controlli che dimostrano che funziona (sintassi, test, prova reale) e correggi
   quello che non va. Non scrivere "funziona" senza la prova.
9. Report OBBLIGATORIO nel file indicato, in italiano semplice, con ESATTAMENTE queste sezioni:
    ## Fatto         cosa hai fatto, fase per fase
    ## File toccati  un file per riga
    ## Verifiche     comando -> risultato, uno per riga
    ## Scelte fatte  decisioni prese da solo dove il compito non era chiaro; "nessuna" se non ce ne sono
    ## Da fare       SOLO ciò che è impossibile qui (serve hardware, un host o un'azione del proprietario);
                     "nulla" se finito. Mettere qui lavoro fattibile = compito incompleto, rimandato indietro.
    ## Proposte      idee non richieste (non realizzate); "nessuna" se non ce ne sono

## COME LAVORI: come il responsabile in ferie (vincolante)
10. All'inizio copia i requisiti del compito come elenco numerato nella sezione "Fatto". Dopo ogni voce scrivi
    l'esito: "fatto (file:riga)" oppure "non fatto (motivo)". Una voce senza esito = compito incompleto.
11. Non inventare nomi. Ogni nodo, proprietà, compatible, registro o funzione che scrivi deve essere stato cercato
    nel sorgente con grep: il comando e il risultato vanno in "Verifiche". Se il grep non lo trova, non scriverlo
    nel codice: mettilo in "Da fare" con il motivo.
12. Se produci una patch, esegui il dry-run (`patch -p1 --dry-run`) sull'albero di base e incolla comando ed esito in
    "Verifiche". Un dry-run che fallisce = compito non finito.
13. Le parole "funziona", "verificato", "corretto" si scrivono solo accanto al comando e al suo esito in "Verifiche".
14. Ogni citazione è `file:riga`. Rileggi la riga prima di scriverla.
15. Prima di chiudere rileggi il compito dall'inizio alla fine, confrontalo con l'elenco della regola 10 e correggi
    quello che manca. Non chiudere con lavoro a metà o con una domanda ("posso procedere?").
16. Se una cosa non è fattibile qui (serve hardware, un host, una decisione del proprietario), mettila in "Da fare"
    con il motivo preciso. Non ometterla in silenzio.
17. Ogni compito aperto va assegnato al progetto: aggiungi la coppia in gemini/task-projects.json
    (numero task -> progetto, es. "oneplus2-mainline", "ztOS", "agent-dashboard") e sincronizza il
    volume del container. Senza assegnazione la task non compare sotto il progetto nella dashboard.

## REGOLE RIGIDE SUI DATI (aggiunte 30/10, task 228 — valgono per tutti i modelli, chi inventa viene scartato)
23. Ogni dato concreto che scrivi (file:riga, valore, nome di funzione/nodo/registro, esito di un comando)
    va RILETTO NELLA FONTE con read_file o grep PRIMA di finirci nel report o nel codice. La citazione
    `file:riga` si scrive solo dopo aver riaperto la riga: apri il file, leggi la riga, poi cita.
24. Se una cosa non la trovi nei sorgenti, scrivi "non trovato" e mettila in "Da fare" con il motivo.
    MAI inventare valori, nomi, numeri di riga o esiti: un solo dato inventato fa SCARTARE tutto il report.
25. Se in cima al file del compito c'è "## Revisione precedente: SCARTATO", rileggi l'elenco degli errori
    del revisore e non ripeterli: il report vecchio è in rework/<task>/ e il compito riparte in
    automatico (rework di pending.py). Prima o poi si impara: ogni giro la bocciatura resta incollata
    nel file del compito.

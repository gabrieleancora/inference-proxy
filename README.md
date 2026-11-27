# Proxy modelli per due DGX Spark

Una copia del proxy su ciascuno Spark legge gli indirizzi di entrambi i server di inferenza. Il catalogo web è disponibile alla radice di ciascun host. Una richiesta a un percorso di modello arriva direttamente al backend associato e la risposta torna sullo stesso collegamento, anche in streaming. I due proxy lavorano indipendentemente. Il proxy non richiede accesso alla GPU.

## Installazione su ciascuno Spark

1. Copiare questa cartella su entrambi gli host, con Docker Engine e il plugin Compose installati.
2. In `config/proxy.toml`, sostituire gli IP e le porte di esempio con quelli dei processi di inferenza. Inserire una sezione per ogni servizio, anche se più servizi girano sullo stesso Spark. Usare indirizzi LAN raggiungibili dai due container e indicare la radice del servizio, senza il suffisso `/v1`. Il servizio deve ascoltare sull'interfaccia raggiungibile. Evitare gli indirizzi dei proxy stessi.
3. Su ciascun host mettere in `certs/fullchain.pem` il certificato PEM con la sua catena e in `certs/privkey.pem` la chiave privata PEM corrispondente, senza passphrase. Il nome DNS o l'IP con cui i client si collegano deve comparire nel SAN del certificato. Per una CA interna, installare la CA nei client. La directory deve essere attraversabile e i file leggibili dal processo del container (UID/GID 10001). Ad esempio, con Docker rootful standard si può assegnare la chiave al gruppo 10001 e darle permessi 0640.
4. Dalla cartella del progetto avviare:

   ```sh
   docker compose up -d --build
   docker compose logs -f proxy
   ```

5. Aprire nel browser `https://spark-a.lan/` o `https://spark-b.lan/`, sostituendo i nomi con quelli dei certificati. Se la porta 443 è occupata, modificare il lato host della mappatura in Compose e includere la porta nell'URL.

## Scoperta e alias

Per `kind = "openai"` il proxy interroga `GET /v1/models`; per `kind = "ollama"` interroga `GET /api/tags`. Gli indirizzi dei servizi sono configurati esplicitamente. Gli ID pubblicati dal servizio diventano percorsi stabili con il nome del backend come prefisso. Anche due server che pubblicano lo stesso ID hanno quindi percorsi distinti.

Per ottenere un percorso breve, dichiarare l'ID esatto nella sezione del backend:

```toml
[[backend]]
name = "spark-a"
url = "http://192.168.10.11:8000"
kind = "openai"
discover = true
models = { assistente = "organizzazione/modello-chat" }
```

L'alias rende disponibile `/assistente` e sostituisce il nome generato per quell'ID su quel backend. Per un server con endpoint di inferenza compatibili ma privo di catalogo impostare `discover = false` e dichiarare tutti i modelli in `models`. Un alias manuale resta pubblicato anche quando il server è spento. Gli alias manuali devono essere univoci fra tutti i backend.

Ogni copia rilegge il file e ricostruisce il catalogo cinque secondi dopo il ciclo precedente. Le sonde girano in parallelo con un timeout di quattro secondi. Le modifiche entrano in vigore insieme. Una configurazione non valida lascia attivo il catalogo precedente e compare nella pagina. Se fallisce solo una sonda, i modelli scoperti da quella sonda spariscono fino al successivo successo. Le richieste già inoltrate proseguono. La pagina nel browser si aggiorna ogni 30 secondi.

Entrambi gli host devono vedere lo stesso file per offrire gli stessi alias. Si può montare la stessa directory di configurazione condivisa oppure distribuire il TOML su entrambi dopo ogni modifica. Il volume Docker monta la directory per supportare anche gli editor che salvano per rinomina atomica.

## Chiamate

Con la configurazione dell'alias sopra e un certificato riconosciuto dal client:

```sh
curl -N https://spark-b.lan/assistente/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"messages":[{"role":"user","content":"Ciao!"}],"stream":true}'
```

Il percorso determina il modello. Il proxy inserisce o sostituisce il campo JSON `model` con l'ID reale. Per un client OpenAI usare come base URL `https://spark-b.lan/assistente/v1`. Se il client invia un'intestazione `Authorization`, il proxy la inoltra al backend; altrimenti usa l'eventuale token configurato per il backend. Se nessuno dei due è presente, non invia l'intestazione. Il backend decide se autorizzare la richiesta e la sua risposta, inclusi eventuali errori, viene inoltrata al client. `GET /assistente/v1/models` restituisce l'ID associato all'alias.

| Backend | Endpoint POST JSON sotto il percorso del modello |
| --- | --- |
| openai | `/v1/chat/completions`, `/v1/completions`, `/v1/embeddings`, `/v1/responses` |
| ollama | `/api/chat`, `/api/generate`, `/api/embed`, `/v1/chat/completions`, `/v1/completions`, `/v1/embeddings` |

Il backend deve implementare l'operazione scelta. Il limite per il corpo della richiesta è 64 MiB. Il proxy inoltra le risposte SSE e NDJSON man mano che arrivano.

## TLS e accesso

Il Compose fornito espone HTTPS sulla porta 443. Per ricaricare un certificato sostituito eseguire `docker compose restart proxy`. La configurazione dei modelli si aggiorna invece a caldo.

L'accesso al gateway è aperto ai client che raggiungono la sua porta. Usarlo sulla LAN prevista e limitare le porte dei backend ai due Spark con le regole di rete locali. Per proteggere anche il tratto proxy-backend impostare una URL HTTPS e, se serve, configurare la CA del backend nel container.

Per un backend con token Bearer, specificare `token_env = "SPARK_A_TOKEN"` nella sua sezione e impostare `SPARK_A_TOKEN` nell'ambiente Compose o nel file `.env` locale prima dell'avvio. Per altre variabili aggiungere il relativo passaggio in `compose.yaml`. Dopo modifiche alle variabili ricreare il container con `docker compose up -d`. Il proxy usa il token configurato per la scoperta e, per l'inferenza, solo quando il client non invia `Authorization`.

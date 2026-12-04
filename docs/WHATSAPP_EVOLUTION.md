# WhatsApp con Evolution API

La cola `whatsapp_outbox` ya guarda cada aviso. Este adaptador la envia por
[Evolution API](https://github.com/evolution-foundation/evolution-api), que
expone un REST simple y permite dos modos:

- **Baileys**: gratis, conecta un WhatsApp Web por QR. No oficial y con riesgo
  de bloqueo. Usalo solo con un numero de prueba.
- **Cloud API oficial de Meta**: legal y estable, pero los mensajes proactivos
  requieren plantillas aprobadas y pueden cobrarse.

Barena no cambia cuando cambias de modo: solo llama
`POST /message/sendText/{instancia}`.

## 1. Levantar Evolution

```bash
docker compose -f docker-compose.whatsapp.yml up -d
```

Queda en `http://localhost:8080`. La clave del gateway es
`EVOLUTION_API_KEY` (por defecto `cambia-esta-clave`; cambiala).

## 2. Crear la instancia y conectar el numero

Modo Baileys (prueba):

```bash
curl -X POST http://localhost:8080/instance/create \
  -H "apikey: TU_CLAVE" \
  -H "Content-Type: application/json" \
  -d '{"instanceName":"barena","integration":"WHATSAPP-BAILEYS","qrcode":true}'
```

La respuesta trae el QR. Tambien puedes pedirlo con:

```bash
curl -H "apikey: TU_CLAVE" http://localhost:8080/instance/connect/barena
```

Escanealo desde WhatsApp del numero de prueba.

Modo Cloud API oficial: crea la instancia desde el panel de Evolution con la
integracion de WhatsApp Business y los datos de Meta (Phone number ID, WABA ID
y token). El adaptador de Barena no cambia.

## 3. Variables del backend

En local (`.env`) y en Vercel (Production):

```
EVOLUTION_API_URL=https://tu-gateway-publico
EVOLUTION_API_KEY=la-clave-del-gateway
EVOLUTION_INSTANCE=barena
WHATSAPP_CRON_SECRET=un-secreto-largo-y-aleatorio
```

Vercel no alcanza `localhost`: para probar desde produccion expone Evolution
con HTTPS (VPS, Railway, Fly.io o un tunel temporal). En Vercel solo van las
variables, no el contenedor.

## 4. Procesar la cola

Manual, con sesion de organizador o super admin:

```
POST /api/v1/whatsapp/outbox/procesar?limite=10
```

Automatico, desde un cron externo (cron-job.org, EasyCron, Supabase pg_cron):

```
POST /api/v1/whatsapp/outbox/procesar-cron?limite=10
Header: X-WhatsApp-Secret: <WHATSAPP_CRON_SECRET>
```

Programalo cada 5 minutos. El endpoint procesa un lote pequeno para no exceder
el limite de tiempo de Vercel.

## 5. Estados y reintentos

- `borrador`: recien encolado.
- `enviado`: Evolution acepto el mensaje.
- `error`: fallo el envio; se reintenta hasta 3 veces.

Un advisory lock de Postgres impide que dos procesos (cron y staff) envien el
mismo lote a la vez.

## 6. Verificacion

```bash
python -m unittest tests.test_whatsapp -v
```

La prueba cubre envio correcto, error sin romper el lote, lock ocupado y falta
de configuracion (503).

## Limites conocidos

- `enviado` significa que Evolution acepto el mensaje, no que el telefono lo
  leyo.
- Si Evolution acepta el mensaje y falla el commit en la base, el reintento
  puede duplicarlo. La ventana es minima.
- Baileys puede caerse cuando WhatsApp cambia el protocolo; hay que reconectar
  el QR.
- Cloud API no permite texto libre fuera de la ventana de 24 h: hay que crear
  plantillas aprobadas para los avisos proactivos.

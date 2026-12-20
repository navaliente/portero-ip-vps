# Cuaderno de Implementación Paso a Paso: Videoportero IP en la Nube (KD9203 + Asterisk VPS + Push + App Móvil)

Este cuaderno documenta **cosa por cosa** cada etapa realizada en el proyecto y sirve como manual operativo de instalación desde el cableado físico en el edificio hasta el servidor VPS, el Proxy Push, el Panel Web de Códigos QR y la App Móvil de los vecinos.

---

## Arquitectura General del Sistema

```
[Frente de Calle KD9203] ◄── 12V DC (Cable 2x1.5mm²) ── [Fuente 12V + Batería UPS en caja interior]
         │
    (Cable UTP Cat5e/6)
         │
         ▼
[Router del Edificio (NAT)]
         │
     (Internet)
         │
         ▼
┌─────────────────────────────────────────────────────────────────────────┐
│ VPS EN LA NUBE (Ubuntu 22.04 / Debian 12 - 1 vCPU, 2 GB RAM, IP Fija)   │
│                                                                         │
│  1. Asterisk PBX (PJSIP)                                                │
│     - Puerto 5060 (UDP/TCP) y 5061 (TLS): Registra al KD9203 (Ext 8000) │
│     - Puerto 8080 (WS) y 8089 (WSS)     : Conecta App Móvil WebRTC      │
│     - Puertos 10000-20000 (UDP)         : Audio + Video H.264           │
│                                                                         │
│  2. Proxy Push (Flexisip + push_wakeup.py FCM HTTP v1)                  │
│     - Puertos 5062 (TCP/UDP) y 5063 (TLS): Conecta App Linphone         │
│     - Despierta celulares con pantalla apagada (Android Doze / iOS)     │
│                                                                         │
│  3. Panel Web Ligero y Servidor QR (Puerto 8088)                        │
│     - Muestra estado Online/Offline del portero 8000 y departamentos    │
│     - Crea/elimina departamentos y genera Códigos QR de configuración   │
└─────────────────────────────────────────────────────────────────────────┘
         │
   (Push FCM/APNs + Videollamada H.264)
         │
         ▼
[Celulares de los Vecinos (App Edificio / App Linphone)]
  - Despiertan con pantalla bloqueada (CallKit / ConnectionService)
  - Ven la cámara H.264 del KD9203 en vivo y hablan con la visita
  - Tocan "ABRIR PUERTA (#)" -> Envía DTMF '#' -> Activa el relé de cerradura
```

---

## ETAPA 1: Instalación Física y Red Local (Frente KD9203)

1. **Alimentación Eléctrica (12V DC)**:
   - Instalar la fuente de alimentación de `12V DC / 2A` con respaldo de batería (UPS 12V) dentro de una caja estanca en el interior del edificio (nunca dejar la fuente accesible desde la calle).
   - Llevar par de cobre `2 x 1.5 mm²` desde la fuente hasta la bornera `12V / GND` del frente **KD9203** para evitar caída de tensión al accionar la cerradura.
2. **Cerradura Eléctrica / Electroimán**:
   - Conectar el destrabador eléctrico (12V) al relé de puerta (**Door Lock Relay `NO/COM/NC`**) del KD9203 colocando el diodo volante (incluido con el frente) en paralelo a la bobina de la cerradura para proteger el relé contra picos inductivos.
3. **Datos (Ethernet)**:
   - Conectar un cable UTP (`Cat5e` o `Cat6`) desde el puerto RJ45 del KD9203 hasta el switch/router de internet del edificio.
   - **Importante**: No hace falta abrir puertos (Port Forwarding) en el router del edificio, ya que el KD9203 inicia la conexión saliente hacia la IP pública del VPS.

---

## ETAPA 2: Contratación y Preparación del VPS en la Nube

1. **Especificaciones del VPS**:
   - **Sistema Operativo**: Ubuntu 22.04 LTS / 24.04 LTS o Debian 12.
   - **Recursos**: `1 vCPU`, `2 GB RAM`, `20-40 GB SSD`.
   - **Red**: `1 Dirección IPv4 Pública Fija`.
2. **Subir el repositorio al VPS**:
   Conectarse por SSH al VPS (`ssh root@TU_IP_VPS`) y clonar el repositorio:
   ```bash
   apt update && apt install -y git
   git clone https://github.com/navaliente/portero-ip-vps.git
   cd portero-ip-vps
   chmod +x scripts/*.sh
   ```

---

## ETAPA 3: Instalación de Asterisk PBX, Seguridad y Video H.264

**¿Qué hace esta etapa?**
Configura Asterisk con el motor `PJSIP` ([`asterisk/pjsip.conf`](asterisk/pjsip.conf)), el plan de marcado ([`asterisk/extensions.conf`](asterisk/extensions.conf)), el servidor WebSocket ([`asterisk/http.conf`](asterisk/http.conf)), el rango RTP `10000-20000` ([`asterisk/rtp.conf`](asterisk/rtp.conf)), el firewall **UFW** y la protección anti-hackeo **Fail2ban**.

### Ejecución paso a paso en el VPS:
```bash
sudo bash scripts/install_vps.sh
```
*(Opcional: Si tienes un dominio apuntando al VPS, ejecuta `sudo bash scripts/install_vps.sh portero.tudominio.com` para obtener un certificado SSL Let's Encrypt automático).*

### ¿Qué queda configurado al terminar este script?
- **Extensión `8000`**: Reservada para el frente de calle **KD9203**.
- **Extensiones iniciales (`101`, `102`, `201`)**: Cada departamento se crea en **doble perfil simultáneo** (compartiendo la misma contraseña):
  - `[101]` (`endpoint-base`): Para apps SIP estándar como **Linphone** o monitores interiores.
  - `[101-webrtc]` (`endpoint-webrtc`): Para la **App Móvil propia del edificio (Flutter WebRTC)**.
- **Archivo de credenciales**: Todas las contraseñas autogeneradas quedan guardadas en `/root/credenciales_portero.txt`.

---

## ETAPA 4: Configuración del Proxy Push (Despertar Celulares Bloqueados)

**¿Por qué es crítica esta etapa?**
En Android (modo *Doze*) e iOS, el sistema operativo apaga las conexiones de red en segundo plano cuando la pantalla se bloquea. Para que el celular suene al instante cuando tocan timbre en el KD9203, configuramos dos mecanismos complementarios en el mismo VPS:

1. **Proxy Push Flexisip ([`push/flexisip.conf`](push/flexisip.conf))**: Escucha en los puertos `5062` (TCP/UDP) y `5063` (TLS), retiene la llamada entrante (`fork-late=true`, `wake-up-timeout=35`) y despierta los celulares que usan protocolo SIP Push RFC 8599 (como Linphone).
2. **Despertador Directo Firebase FCM HTTP v1 ([`push/push_wakeup.py`](push/push_wakeup.py))**: Cuando el KD9203 marca a un departamento, Asterisk ejecuta este script en paralelo antes de timbrar. El script firma un token OAuth2 usando `openssl` del sistema (sin instalar paquetes externos) y envía un paquete de datos `HIGH PRIORITY` a Firebase para encender la pantalla de llamada nativa (**CallKit / ConnectionService**) de la App propia del edificio.

### Ejecución paso a paso en el VPS:
```bash
sudo bash scripts/install_flexisip_push.sh
```

> **Para activar el envío directo FCM hacia la App propia**:
> Descarga el archivo JSON de cuenta de servicio desde *Firebase Console $\rightarrow$ Configuración del proyecto $\rightarrow$ Cuentas de servicio* y cópialo en el VPS como:
> `/etc/asterisk/firebase-service-account.json`

---

## ETAPA 5: Instalación del Panel Web Ligero y Servidor QR (Puerto 8088)

**¿Qué hace esta etapa?**
Instala el servicio `portero-panel.service` ([`panel-admin/app.py`](panel-admin/app.py)) que consume solo `~12 MB de RAM` y ofrece una interfaz web protegida por contraseña en `http://<IP_PUBLICA_VPS>:8088/admin`.

### Ejecución paso a paso en el VPS:
```bash
sudo bash scripts/install_panel_admin.sh
```

### Funciones del Panel Web:
1. **Monitor en vivo**: Muestra si el **Frente KD9203 (`8000`)** está `Online` y cuántos celulares están conectados en cada departamento (`SIP` y `Push`).
2. **Alta y Baja de Departamentos**: Permite crear nuevos departamentos (ej. `304`, `401`) o eliminarlos con un clic, recargando Asterisk automáticamente.
3. **Generador de Código QR (2 modos)**:
   - **Pestaña "QR App Edificio (JSON)"**: Para escanear desde la App propia del edificio.
   - **Pestaña "QR Linphone (XML)"**: Para escanear desde la app gratuita Linphone (*Asistente $\rightarrow$ Obtener configuración remota*).

---

## ETAPA 6: Configuración del Frente de Calle KD9203 (Interfaz Web Local)

Conéctate con una notebook a la red del edificio, abre en el navegador la IP local del **KD9203** y carga los datos generados en `/root/credenciales_portero.txt`:

| Sección en el KD9203 | Parámetro | Valor a Configurar |
| :--- | :--- | :--- |
| **Red (TCP/IP)** | DHCP o IP Fija Local | Activar DHCP (o IP fija dentro del router del edificio con DNS `8.8.8.8`) |
| **Servidor SIP** | Dirección IP del Servidor / Host | `<IP_PUBLICA_DE_TU_VPS>` |
| **Servidor SIP** | Puerto SIP / Transporte | `5060` (`UDP` o `TCP`) |
| **Cuenta SIP** | Extensión / User ID / Auth ID | `8000` |
| **Cuenta SIP** | Contraseña SIP | *(Copiar de `/root/credenciales_portero.txt` o del Panel Web)* |
| **NAT** | Keep-Alive / STUN | Keep-Alive `Activado (30s)` / STUN `stun.l.google.com:19302` |
| **Video** | Códec / Perfil | **`H.264`** (`Baseline Profile` para compatibilidad total iOS/Android) |
| **Video** | Resolución / FPS / Bitrate | `720p (1280x720)` o `640x480` a `15 fps` y **`512 - 768 kbps`** |
| **Apertura (Relé)** | Modo DTMF / Código de Relé 1 | `RFC2833` (o `RFC2833 + SIP INFO`) / Código: **`#`** |
| **Directorio / Botones**| Marcado a departamentos | Que al marcar el depto `101`, llame a la extensión SIP `101` |

---

## ETAPA 7: Configuración de los Celulares de los Vecinos

Tienes dos alternativas listas y compatibles simultáneamente en cada departamento:

### Opción A: Usar la App Propia del Edificio ([`app-movil/`](app-movil/))
1. Compilar el APK desde la carpeta `app-movil` siguiendo [`app-movil/README_APP.md`](app-movil/README_APP.md):
   ```bash
   cd app-movil
   flutter create . --project-name portero_ip_app
   flutter pub get
   flutter build apk --release
   ```
2. Instalar la app en el celular del vecino y tocar **"ESCANEAR QR DEL DEPARTAMENTO"**.
3. Escanear el código de la pestaña **"QR App Edificio (JSON)"** en el Panel Web (`http://<IP_VPS>:8088/admin`).
4. ¡Listo! El celular queda registrado con video H.264 en vivo, botón **"VER CÁMARA DE CALLE (8000)"** y botón gigante verde **"ABRIR PUERTA (ENVIAR #)"**.

### Opción B: Usar la App Gratuita Linphone
1. Instalar **Linphone** desde Google Play Store o Apple App Store.
2. Abrir **Linphone $\rightarrow$ Menú ($\equiv$) $\rightarrow$ Asistente $\rightarrow$ Obtener configuración remota**.
3. Tocar el ícono de **Escanear QR** y apuntar a la pestaña **"QR Linphone (XML)"** del Panel Web (`http://<IP_VPS>:8088/admin`).
4. Al atender una llamada del portero, presionar **`#`** en el teclado numérico para abrir la puerta.

---

## ETAPA 8: Pruebas de Verificación y Diagnóstico

1. **Verificar en el Panel Web (`https://vps-6615824-x.dattaweb.com/admin`)**:
   - Comprobar que la extensión `8000` (Frente KD9203) figure como **`Online (1 SIP)`**.
   - Comprobar que el departamento figure como **`Online`**.
2. **Prueba de Monitoreo desde el Celular**:
   - Desde la App del celular, llamar al **`8000`** (o tocar *"VER CÁMARA DE CALLE (8000)"*). Debe verse el video H.264 del frente y escucharse el audio de la calle.
3. **Prueba de Timbre con Pantalla Apagada y Apertura (`#`)**:
   - Bloquear la pantalla del celular.
   - Marcar `101` en el frente de calle **KD9203**.
   - El celular debe encender la pantalla con la llamada entrante, mostrar el video H.264 al atender y accionar el relé de 12V al tocar **`ABRIR PUERTA (#)`**.

---

## ETAPA 9: Monitores Interiores y Escalabilidad de Departamentos

### 1. ¿Hasta cuántos departamentos soporta cada portero `DS-KD9203-ME6`?
- **Capacidad de directorio en el frente `DS-KD9203-ME6`**: Soporta hasta **2.000 departamentos / contactos** y hasta **10.000 tarjetas Mifare / rostros**.
- **Capacidad de tu VPS (`1 vCPU / 2 GB RAM` con Asterisk)**: Soporta cómodamente **entre 150 y 300 departamentos** registrados en simultáneo y hasta **15 videollamadas H.264 al mismo tiempo**.
- **Sin cableado vertical**: No necesitas tirar cables UTP a cada piso si los vecinos usan la App en su celular o un monitor interior con Wi-Fi conectado al router de cada departamento.

### 2. ¿Qué monitores físicos se pueden poner en un departamento o casa?
Como el portero trabaja contra tu central Asterisk en la VPS (por Internet), el monitor del departamento **debe soportar registro SIP Estándar (Standard SIP Proxy)** o estar en la misma red LAN del frente:

| Modelo de Monitor | ¿Tiene Wi-Fi? | ¿Sirve conectado al Wi-Fi del vecino hacia la VPS? | Notas de Instalación |
| :--- | :---: | :---: | :--- |
| **Hikvision `DS-KH6220-LE1`** | ❌ No (solo cable red + PoE) | ⚠️ Limitado en firmware original | Conviene solo si está cableado al mismo switch local del edificio. |
| **Hikvision `DS-KH6320-WTE1`** | ✅ **Sí (Wi-Fi + PoE)** | ✅ **Sí** (Configurando *SIP Estándar / PBX*) | Muy estético, pantalla táctil 7". Requiere fuente 12V DC si se usa por Wi-Fi sin cable de red. |
| **Akuvox `C313W` (7" Linux)** | ✅ **Sí (Wi-Fi + PoE)** | ✅ **100% Nativo SIP + H.264** | **Recomendado para conectar al Wi-Fi del cliente**. 100% compatible con Asterisk VPS y abre con `#`. |
| **Fanvil `i51W` / `i52W` / `i53W`** | ✅ **Sí (Wi-Fi + PoE)** | ✅ **100% Nativo SIP + H.264** | Se registra como una extensión más (ej. `101`) en el mismo departamento junto con los celulares. |

> **Nota sobre múltiples pantallas y celulares en el mismo departamento**:
> Gracias al comando `PJSIP_DIAL_CONTACTS` en [`asterisk/extensions.conf`](asterisk/extensions.conf), cuando tocan timbre al **`101`**, suenan **al mismo tiempo** el monitor Wi-Fi de la pared y los celulares de toda la familia registrados con la extensión `101`.

---

## ETAPA 10: Conexión del Switch de Prueba (`ST106PDI-2-65`) y Cambio de Red al Edificio

### 1. Conexión con el Switch PoE `ST106PDI-2-65` (6 puertos: 4 PoE + 2 Uplink)
- **Importante sobre alimentación del `DS-KD9203-ME6`**: El frente `DS-KD9203-ME6` **no se alimenta por PoE estándar**; siempre lleva **fuente de 12V DC (1A o 2A)** en su bornera trasera (`12V` y `GND`).
- El switch PoE `ST106PDI-2-65` detecta automáticamente que el portero no pide PoE y **funciona como un switch común de datos sin quemar nada**:
  - **Puerto `UPLINK 1`**: Cable de red hacia tu Router de Internet.
  - **Puerto `UPLINK 2` o `PoE 2`**: Cable de red hacia tu PC (para configurar).
  - **Puerto `PoE 1`**: Cable de red hacia el conector RJ45 del portero `DS-KD9203-ME6`.

### 2. ¿Cómo cambiar de tu Wi-Fi/Red de prueba a la Red del Edificio?
- En el portero (`DS-KD9203-ME6`) y en los celulares **NO hay que cambiar la IP del servidor**, porque todos apuntan a la IP pública fija de tu VPS (`138.219.41.163` / `vps-6615824-x.dattaweb.com`).
- Para que el portero funcione en cualquier edificio sin tocarle la red:
  1. Entrar a `http://192.168.100.186` -> **Configuración** -> **Red** -> **Ajustes Básicos** -> **TCP/IP**.
  2. Tildar **DHCP (Obtener IP automáticamente)** y verificar que en **DNS Preferido** quede `8.8.8.8` y alternativo `1.1.1.1`.
  3. Guardar cambios. Al enchufarlo al router del edificio, tomará IP automáticamente y se conectará solo a tu VPS.

---

## ANEXO MAESTRO: Credenciales, Contraseñas y Datos Reales del Sistema

### 1. Servidor VPS (DonWeb / Dattaweb Cloud)
| Recurso | Dato / Dirección | Usuario | Contraseña / Detalle |
| :--- | :--- | :--- | :--- |
| **IP Pública Fija (IPv4)** | `138.219.41.163` | - | Host: `vps-6615824-x.dattaweb.com` |
| **Acceso SSH al VPS** | `138.219.41.163` (Puerto `5514` o `22`) | `root` | `<CLAVE_PRIVADA_EN_RESGUARDO>` |
| **CloudPanel (Gestión VPS)** | `https://vps-6615824-x.dattaweb.com:8443` | `navaliente` | `<CLAVE_PRIVADA_EN_RESGUARDO>` (Correo: `alfredonavaliente@gmail.com`) |
| **Usuario Sitio CloudPanel** | `vps-6615824-x` (FTP/SSH local) | `vps-6615824-x` | `<CLAVE_PRIVADA_EN_RESGUARDO>` |

### 2. Panel Web del Portero y App Web de Vecinos
| Interfaz / URL | Dirección Web | Usuario | Contraseña |
| :--- | :--- | :--- | :--- |
| **Panel Administrador + QR (HTTPS)** | `https://vps-6615824-x.dattaweb.com/admin` | `admin` | `<CLAVE_PRIVADA_EN_RESGUARDO>` |
| **Panel Administrador (Puerto directo)** | `http://138.219.41.163:8088/admin` | `admin` | `<CLAVE_PRIVADA_EN_RESGUARDO>` |
| **WebApp Vecino (Depto 101)** | `https://vps-6615824-x.dattaweb.com/vecino?exten=101` | `101` | *(Se autoconfigura desde el link o QR)* |
| **WebSocket Seguro (WSS WebRTC)** | `wss://vps-6615824-x.dattaweb.com/ws` | - | Puerto interno Asterisk: `8089` (WSS) / `8086` (WS) |
| **Consola en Vivo Local (Cámara + Relé + Timbre)** | `http://localhost:8090` (o en Wi-Fi: `http://192.168.100.175:8090`) | - | Comando: `node "panel-admin/servidor_local_en_vivo.js"` |
| **Descarga App Android (`.apk` Local / GitHub)** | `http://192.168.100.175:8090/portero-ip-edificio.apk` | - | Guardado también en [`portero-ip-edificio.apk`](portero-ip-edificio.apk) |

### 3. Cuentas y Contraseñas SIP en Asterisk (`/root/credenciales_portero.txt`)
*Servidor / Dominio SIP: `138.219.41.163` (o `vps-6615824-x.dattaweb.com`) — Puerto SIP: `5060` (UDP/TCP) y `49160` (TCP alternativo)*

| Extensión / Interno | Dispositivo / Departamento | Usuario SIP / Auth ID | Contraseña SIP | Perfil WebRTC Asociado |
| :---: | :--- | :---: | :--- | :---: |
| **`8000`** | **Frente de Calle Hikvision `DS-KD9203-ME6`** | `8000` | **`<CLAVE_PRIVADA_EN_RESGUARDO>`** | - |
| **`101`** | **Departamento 101** | `101` | **`<CLAVE_PRIVADA_EN_RESGUARDO>`** | `101-webrtc` (misma clave) |
| **`102`** | **Departamento 102** | `102` | **`<CLAVE_PRIVADA_EN_RESGUARDO>`** | `102-webrtc` (misma clave) |
| **`201`** | **Departamento 201** | `201` | **`<CLAVE_PRIVADA_EN_RESGUARDO>`** | `201-webrtc` (misma clave) |

### 4. Frente de Calle Físico (`Hikvision DS-KD9203-ME6`)
| Parámetro | Valor Configurado |
| :--- | :--- |
| **Modelo y Firmware** | `DS-KD9203-ME6` (`V3.5.0 build 241114`) |
| **Dirección MAC** | `a4:d5:c2:64:37:11` |
| **IP Local actual (en tu red)** | `http://192.168.100.186` (Máscara `255.255.255.0`, Puerta de enlace `192.168.100.1`) |
| **Usuario de Administración (Web / iVMS-4200 / SADP)** | `admin` |
| **Contraseña de Activación del Portero** | **`<CLAVE_PRIVADA_EN_RESGUARDO>`** |
| **Configuración SIP grabada en el equipo** | Habilitado (`true`), Servidor `138.219.41.163`, Puerto `5060`, Usuario `8000`, Clave `<CLAVE_PRIVADA_EN_RESGUARDO>` |
| **Departamentos precargados en el Portero (`PhoneNumberRecords` y `UserInfo`)** | **`101`** (ID `10010110101`), **`102`** (ID `10010110102`), **`201`** (ID `10010110201`) |

### 5. Reglas que deben estar abiertas en el Firewall Externo de DonWeb (`micuenta.donweb.com`)
Para que el portero y las llamadas de voz/video atraviesen el firewall perimetral de DonWeb (**Mis Servicios -> Cloud & IaaS -> Firewall**):
1. **SIP Estándar**: Protocolo **UDP y TCP**, Puerto **`5060`**, Origen `0.0.0.0/0`.
2. **Audio y Video H.264 (RTP)**: Protocolo **UDP**, Rango de puertos **`10000` a `20000`**, Origen `0.0.0.0/0`.
3. **Web y Panel QR**: Protocolo **TCP**, Puertos **`80`, `443`, `8088`, `8089`**, Origen `0.0.0.0/0`.
4. **SSH Administración**: Protocolo **TCP**, Puertos **`22` y `5514`**, Origen `0.0.0.0/0`.

---

## 🔒 Registro de Avances — PorteroCloud v1.1 (`valiente.tech`) • 15-16/11/2026

### 1. Descarga Directa desde la VPS (Android + iPhone PWA)
- **Página pública de instalación:** `https://vps-6615824-x.dattaweb.com/instalar`
- **APK Android v1.1.0 directo desde la VPS (`107,444,799` bytes):** `https://vps-6615824-x.dattaweb.com/porterocloud.apk`
  - **SHA-256 oficial verificado:** `d8c7d03f57ee78cc4e26d9eb700f9a3f5512fd898126c56be55dfbb739cab045`
- **iPhone (iOS):** Soporte PWA en `/vecino` y `/instalar` (`manifest.json`, `icon.svg`, `apple-mobile-web-app-capable`). Se instala desde **Safari → Compartir → Agregar a pantalla de inicio**.
- **Política de Privacidad y Descargo Legal (Play Store):** `https://vps-6615824-x.dattaweb.com/privacidad` (`HTTP 200`).

### 2. Seguridad, Cero Claves en Plano y Propiedad Intelectual
- **Limpieza de credenciales:** eliminadas todas las contraseñas en texto plano del repositorio (`git grep` = 0 coincidencias). `ADMIN_PASS` se lee exclusivamente desde la variable de entorno `PANEL_PASS` del servicio en la VPS.
- **Cabeceras HTTP de seguridad en `panel-admin/app.py`:** `X-Content-Type-Options: nosniff`, `X-Frame-Options: SAMEORIGIN`, `Referrer-Policy: strict-origin-when-cross-origin`.
- **Propiedad Intelectual & Descargo de Responsabilidad:** `© 2026 valiente.tech — Todos los derechos reservados` incorporado en `/instalar`, `/privacidad` y dentro de la app móvil ([settings_screen.dart](app-movil/lib/screens/settings_screen.dart)).

### 3. Sistema de Titular + hasta 5 Familiares (Credenciales Técnicas Ocultas)
- **Privacidad en la app:** el usuario final **no ve** IP del servidor, URL WebSocket ni contraseña SIP *(solo accesible para soporte tocando 5 veces el título "Ajustes y Familia")*.
- **1 Titular por departamento:** administra su unidad desde **Mi Familia (Titular)** en la app, generando códigos de invitación (`FAM-<depto>-<4digitos>`) para hasta **5 familiares** y pudiendo **revocar/quitar permisos** con 1 toque (`/api/family/register-owner`, `/api/family/status`, `/api/family/add`, `/api/family/revoke`, `/api/family/join`).
- **Para Google Play Console:** último App Bundle firmado listo en [`porterocloud-playstore.aab`](porterocloud-playstore.aab) (`82,464,716` bytes, paquete `com.navaliente.porteroip`, build GitHub Actions `43796307286`).
- **Comando rápido para actualizar el panel en la VPS (consola VNC):** `curl -sL tinyurl.com/2d2bnuue | bash`

---

## 🌐 Registro de Avances — Migración a Red Claro y Radar de Bots • 30/11-01/12/2026

### 1. Radar de Bots con Inteligencia de Atacantes (`/superadmin`)
- **Despliegue en VPS (`panel-admin/app.py`, commit `d4d2781`):** enriquecida la tabla de **Radar de Bots** en `https://vps-6615824-x.dattaweb.com/superadmin`.
- **Columnas incorporadas:**
  - `IP / Puerto`: IP atacante y puerto de origen detectado en Asterisk.
  - `País / Ciudad / ISP`: geolocalización vía `ip-api.com` cacheada en `/etc/asterisk/ip_geo_cache.json`.
  - `Intentos / Ext.`: cantidad de intentos, métodos SIP (`INVITE` / `REGISTER`) y extensiones atacadas.
  - `Perfil / SO probable`: clasificación inferida por comportamiento SIP + ISP (ej. `Escáner SIPVicious / Python (Linux)`, `Botnet VoIP / Toll-Fraud (Linux)` y etiqueta `· Datacenter`).

### 2. Traslado del Portero a Red Claro Argentina (`192.168.1.0/24`)
- **Diagnóstico de conexión en nueva red:**
  - Si el portero quedó con IP fija del rango anterior (`192.168.100.186` / `.189`), el router nuevo (`192.168.1.1`) no lo lista hasta reconfigurar IP o activar DHCP.
  - En módems/ONT de Claro Argentina, conectar preferentemente en **LAN 1** (algunos puertos LAN 3/4 pueden estar aislados para IPTV/bridge) y verificar encendido del LED de enlace / alimentación (12V DC o PoE 802.3af/at).
- **Herramienta de detección por Capa 2 (`Hikvision SADP Tool`):**
  - Descargado instalador oficial en Windows (`SADP_EN.zip` -> `SADP.exe` en Carpeta Descargas). Permite detectar y cambiar IP/DHCP del portero aunque esté en otra subred.
- **Parámetros fijos recomendados para la red de Claro (Gateway `192.168.1.1`, IP pública `181.238.22.219`):**
  - **Portero 1 (Ext. `8000`):** IP `192.168.1.186` | Máscara `255.255.255.0` | Gateway `192.168.1.1` | DNS `8.8.8.8` / `1.1.1.1`.
  - **Portero 2 (Ext. `8001`):** IP `192.168.1.189` | Máscara `255.255.255.0` | Gateway `192.168.1.1` | DNS `8.8.8.8` / `1.1.1.1`.
- **Conexión con VPS y Carga de Usuarios:**
  - El portero mantiene su registro SIP hacia `138.219.41.163:5060` (`vps-6615824-x.dattaweb.com`) y sus 36 departamentos precargados.
  - La carga y administración de usuarios, departamentos y QR de **Linphone** se realiza directamente desde `/superadmin` y `/consorcio`.
  - **Verificación post-traslado:** al enchufar el portero en Claro, confirmar en `/superadmin` que figure **`P1(8000): ON`** y verificar en el Radar de Bots que la IP pública `181.238.22.219` no quede bloqueada.

### 3. Estado al 01/12/2026 (noche) — Portero en Claro funcionando, video pendiente
- **IP fija aplicada por ISAPI al Portero 1** (MAC `a4:d5:c2:64:37:11`): `192.168.1.186` / `255.255.255.0` / GW `192.168.1.1` / DNS `8.8.8.8` - `1.1.1.1` → respuesta `OK`.
- **Portero conectado en Claro:** `/superadmin` muestra **`P1(8000): ON`**. En Asterisk: `8000` registrado por UDP desde la IP pública `181.116.43.182` (`Avail`).
- **Problema abierto:** en Linphone **el audio funciona, pero no llega la cámara del portero** (solo se ve la cámara propia). Antes, en la red anterior, el video funcionaba.
  - Revisado: H.264 activo en Linphone y en el portero; Asterisk con `allow=(ulaw|alaw|opus|h264)`, `direct_media=false`, `rtp_symmetric=true`, `max_video_streams=1`.
  - Sospecha principal: **SIP ALG del módem de Claro** rompiendo el canal de video. **No se puede tocar el módem** (tiene conectado un sistema de cámaras).
- **Puertos SIP alternativos agregados en la VPS** (`/etc/asterisk/pjsip.conf`, Asterisk reiniciado y verificado escuchando): **UDP `5070`**, **UDP `49160`** y **TCP `49160`**. El usuario cambió en el portero el puerto a `49160`; queda **pendiente confirmar** si registra por ese puerto y si vuelve el video.
- **Logger SIP activado** en Asterisk para `181.116.43.182` (portero) y `143.202.32.29` (PC de administración).
- **SSH de la VPS:** Fail2ban corta las conexiones seguidas desde `143.202.32.29`. Pendiente decidir si se agrega esa IP a la lista blanca (`ignoreip`) del jail `sshd`.

### 4. Plan para el próximo día — Administración remota sin tocar el módem (Tailscale)
- Tailscale ya instalado en `desktop-8dthssi` (PC) y `laptop-57t41j44` (laptop).
- **Paso 1 (con la laptop en el Wi-Fi de Claro):** en PowerShell como administrador ejecutar `tailscale up --advertise-routes=192.168.1.186/32` y aprobar la ruta en https://login.tailscale.com/admin/machines (**laptop-57t41j44 → Edit route settings**). Así solo se comparte el portero, no las cámaras.
- Con el túnel activo: desde la PC revisar/corregir por ISAPI el video, el puerto/transporte SIP y capturar una llamada de prueba en la VPS.
- **Paso 2 (permanente):** dejar un equipo fijo en esa red (Raspberry Pi o mini PC) con la misma ruta de Tailscale y sumar en `/superadmin` una sección **"Portero remoto"** (estado, SIP, video, reinicio, apertura de puerta).
- **Alternativa sin hardware:** activar Hik-Connect en el portero y administrarlo con iVMS-4200.

### 5. Estado al 02–03/12/2026 — Puerto `19999`, APK `PorteroCloud` y diagnóstico de video
- **Portero `8000` (`DS-KD9203-ME6`, `YATE/5.5.0`) estable en Claro:**
  - Registrado en Asterisk por **UDP puerto `19999`** (`transport-udp-19999`, evitando SIP ALG en `5060`) desde la IP pública dinámica detectada `181.116.43.182:35809` (`Avail`).
  - No hay IP fija del router de Claro en el código del VPS ni en la app: si Claro cambia de IP pública, `8000` se re-registra solo. Tener `192.168.1.186` fija local (o DHCP con reserva) no afecta la conexión saliente hacia la VPS.
  - En prueba directa `8000 -> 9999` en la VPS, el `8000` envió **434 paquetes RTP de video H.264** + audio (`172 bytes`) hacia `138.219.41.163`.
- **SSL y Portería `900` en VPS:**
  - Certificado Let's Encrypt activo para `vps-6615824-x.dattaweb.com`; `https://vps-6615824-x.dattaweb.com/ws` responde `HTTP 101 sip` hacia Asterisk (`127.0.0.1:8089`).
  - Extensión `900` (Portería) agregada en `/etc/asterisk/pjsip_vecinos_extra.conf`, `extensions.conf` y `panel-admin/app.py`.
- **App móvil `PorteroCloud` (`app-movil`):**
  - Actualizada en [intercom_service.dart](file:///c:/Users/alfredo/Desktop/portero%20ip/app-movil/lib/services/intercom_service.dart) (`ec074d4`) para pedir solo audio local (`audio: true, video: false`) y recibir video remoto sin abrir la cámara frontal.
  - APK compilado (`107.604.863` bytes, SHA-256 `8f716c08298ede90d7dbac9eaa458415e7310632d939d91753bd90bc73c66fdf`) subido al VPS en `/opt/portero-ip/porterocloud.apk` y verificado en `/instalar` y `/porterocloud.apk` (`HTTP 200`).
  - **Pendiente en la app:** en las pruebas del celular figuró `OFFLINE` (en Nginx/Asterisk no entró ningún `/ws` desde `sip_ua`, mientras que Chrome `/vecino` en el mismo celular/4G sí conectó `101-webrtc` como `EN LÍNEA (WSS)`). Falta agregar `transportType = TransportType.WS` y mostrar errores de `transportStateChanged` en `intercom_service.dart` + recompilar APK.
- **Diagnóstico de por qué no se ve la cámara del `8000`:**
  - **En Linphone (`101`):** Linphone envía un **re-INVITE con `a=recvonly`** apenas atiende el `8000`, y el `DS-KD9203-ME6` congela el video ante re-INVITEs.
  - **En `/vecino` (`101-webrtc` en Chrome):**
    1. Se corrigió en [app.py](file:///c:/Users/alfredo/Desktop/portero%20ip/panel-admin/app.py) el error `PJ_ETOOMANY` en `pjproject` filtrando el SDP de video a solo H.264 (`compactVideoSdp`), se agregó `muted` a `<video id="remoteVideo">`, `Cache-Control: no-store`, reinicio limpio de sesión y reescritura de `a=recvonly` → `a=sendrecv` en el SDP saliente.
    2. En el trace de `00:05:18`, Asterisk negoció `200 OK` con `8000` (`m=video 9856 ... H264/90000`, **`profile-level-id=4D001F`** Main Profile) y devolvió a Chrome `m=video 15576 ... H264/90000` (`profile-level-id=42001F` Baseline, `a=sendonly`).
- **Próximos pasos al retomar:**
  1. Recargar `/vecino` (ya desplegado sin caché y con diagnóstico `ICE: ...` / `Track recibido: ...` en pantalla) y tocar **Ver Cámara (8000)** para confirmar si el bloqueo es ICE/DTLS en 4G o el perfil H.264 (`4D001F` Main vs `42001F` Baseline).
  2. Si el `8000` está enviando H.264 **Main Profile (`4D001F`)** en lugar de **Baseline (`42001F`)**, cambiar el perfil H.264 del canal `101`/`102` del `DS-KD9203-ME6` a `Baseline` vía ISAPI (o Tailscale) y hacer una captura `tcpdump` de RTP durante una llamada `101-webrtc -> 8000` para confirmar si `8000` envía paquetes de video.
  3. Replicar los ajustes de SDP/transporte en `app-movil` (`TransportType.WS` + `compactVideoSdp` + error visible en `transportStateChanged`) y publicar el nuevo APK.

---

### 6. Estado al 08–10/12/2026 — Video HD 1280×720 H.264 RESUELTO (WebRTC + Linphone + PorteroCloud v1.1.1)
- **Causas raíz definitivas encontradas en Asterisk 20.6.0 (`138.219.41.163`) frente al Hikvision `DS-KD9203-ME6` (`YATE/5.5.0`):**
  1. **Descarte silencioso de paquetes RTP `type 96` (`res_pjsip_sdp_rtp.so`):** Al llamar al `8000`, Asterisk ofrece H.264 en PT `99`, pero `YATE/5.5.0` responde `200 OK` con PT `96` y transmite RTP usando PT `96` (incumpliendo RFC 3264). Como Asterisk solo llamaba `ast_rtp_codecs_payloads_xover()` cuando `is_offer == 1`, la tabla RX de `8000` esperaba solo PT `99` y descartaba el 100% del video `type 96`.
     - **Solución aplicada en VPS (`/usr/src/ast-pt96` → `/usr/lib/x86_64-linux-gnu/asterisk/modules/res_pjsip_sdp_rtp.so`):** habilitado `ast_rtp_codecs_payloads_xover()` también en respuestas SDP (backup original en `/root/res_pjsip_sdp_rtp.so.orig`).
  2. **Incompatibilidad de perfil H.264 `4D001F` (Main del KD9203) vs `42801F` (Baseline de Linphone) en `res_format_attr_h264.so`:** `h264_cmp()` devolvía `AST_FORMAT_CMP_NOT_EQUAL` al comparar `PROFILE_IDC` `0x4D` contra `0x42`, provocando que `ast_rtp_codecs_payload_code_tx()` no encontrara el PT negociado por Linphone (`97`) y enviara H.264 con el PT estático `99` (que en Linphone corresponde a `VP8`).
     - **Solución aplicada en VPS (`/usr/lib/x86_64-linux-gnu/asterisk/modules/res_format_attr_h264.so`):** `h264_cmp()` retorna `AST_FORMAT_CMP_EQUAL` para que Asterisk siempre utilice el PT H.264 negociado por cada cliente (`97` en Linphone, `116` en Chrome/WebRTC; backup original en `/root/res_format_attr_h264.so.orig`).
  3. **WebRTC `/vecino` (`panel-admin/app.py` + `asterisk/pjsip.conf`):**
     - `bundle=no` en `[endpoint-webrtc]` (puertos UDP DTLS/SRTP separados para audio y video) y `;stunaddr` deshabilitado en `/etc/asterisk/rtp.conf`.
     - `compactVideoSdp` (solo H.264, sin `extmap` ni candidatos IPv6), `bundlePolicy: 'max-compat'`, finalización rápida ICE en `2s` (`e.ready()`), y audio silencioso de respaldo (`getMonitorAudioStream`) tanto en `startMonitor()` como en `answerCall()`.
     - **Verificación automatizada en Chrome contra `8000`:** `ICE: connected`, video **HD `1280×720`** decodificado (`2055` paquetes / `2.76 MB` / `112` cuadros en 15s) y audio bidireccional (`72 KB`).
  4. **App Android `PorteroCloud` (`app-movil` v1.1.1+3):**
     - Corregido en [intercom_service.dart](file:///c:/Users/alfredo/Desktop/portero%20ip/app-movil/lib/services/intercom_service.dart): agregado `..transportType = TransportType.WS` en `UaSettings` (evita la excepción nula en `sip_ua` que dejaba la app `OFFLINE`), `..iceGatheringTimeout = 2000`, `..sessionTimers = false`, `bundlePolicy: 'max-compat'`, compactación SDP H.264 vía `offerModifiers`, y enlace directo a `call.peerConnection` / `getReceivers()` para adjuntar la pista remota de video H.264 incluso sin `a=msid`.
  5. **Plantilla Linphone (`push/linphone-provisioning-template.xml`):** configurada para aprovisionamiento automático por QR en **TCP (`5060;transport=tcp`)**, video automático en ambos sentidos (`automatically_initiate=1`, `automatically_accept=1`, `720p`), **solo H.264 activo** (`VP8`/`H265`/`AV1` deshabilitados), `media_encryption=none`, y DTMF `#` por RFC 2833.
  6. **Parches definitivos en Asterisk 20.6.0 (blindados con `apt-mark hold asterisk` y respaldados en `/root/asterisk-patches-backup/`):**
     - `res_pjsip_sdp_rtp.so`: habilita `xover` tx→rx en respuestas SDP y mapea `rx[96] = H264` cuando está libre en respuestas de video (`INVITE` y `re-INVITE`), resolviendo el comportamiento de `YATE/5.5.0` del KD9203 que transmite siempre en `type 96` incluso cuando su `200 OK` del `re-INVITE` declara `99`.
     - `res_format_attr_h264.so`: `h264_cmp()` devuelve siempre `AST_FORMAT_CMP_EQUAL` (compatibilidad Main `4D001F` ↔ Baseline `42801F`) y `h264_generate_sdp_fmtp()` emite siempre **`packetization-mode=1`** cuando no viene explícito (indispensable para que Linphone decodifique paquetes fragmentados `FU-A` del KD9203 en llamadas salientes `101 -> 8000`).
     - `pjsip.conf`: `[endpoint-base]` con `media_encryption=sdes` + `media_encryption_optimistic=yes` (acepta tanto SRTP por defecto de Linphone 6.x como RTP plano de MicroSIP/monitores en los 74 departamentos); `[8000]`/`[8001]` con `media_encryption=no`; `[endpoint-webrtc]` con `media_encryption=dtls` y `bundle=no`.
  7. **APK `PorteroCloud v1.1.1+3` desplegado y verificado:** build GitHub Actions `48651905265` (`ee97e47`), subido a `/opt/portero-ip/porterocloud.apk` (`108,243,839` bytes, SHA-256 `0ee04d37e0f3429a4ff5478264011dd83feb3a8c493c1a6f4b49ba350089690a`), verificado `HTTP 200` en `/instalar` y `/porterocloud.apk`.

---

### 7. Checklist de Traslado del Portero `8000` a la Red de Claro (Plug & Play)
- **Cómo quedó configurado el frente físico `DS-KD9203-ME6` (MAC `a4:d5:c2:64:37:11`):**
  - **Red:** **`DHCP` (`addressingType=dynamic`)**. **No cambiar a IP fija antes de trasladarlo.** Al enchufarlo en Claro (`192.168.1.0/24`), tomará automáticamente IP, Gateway (`192.168.1.1`) y DNS de Claro sin quedar incomunicado.
  - **SIP:** `proxy = 138.219.41.163`, `proxyPort = 19999` (evita SIP ALG de Claro en puerto `5060`), `userName = 8000`, `expires = 60s`.
  - **Asterisk VPS:** `[8000]` no guarda ninguna IP fija del router (`rewrite_contact=yes`, `rtp_symmetric=yes`, `force_rport=yes`, `direct_media=no`). Si Claro cambia de IP pública o se corta la luz, el portero se re-registra solo en menos de 60 segundos.
- **Pasos al instalarlo en la red de Claro:**
  1. Enchufar el cable de red del portero preferentemente en **LAN 1** del módem/router de Claro (o switch conectado a LAN 1; evitar puertos aislados de IPTV).
  2. Esperar ~30–60 segundos y verificar en `https://vps-6615824-x.dattaweb.com/superadmin` que **`P1(8000)` figure `ON`**.
  3. Hacer una prueba de timbre desde el portero hacia `101` (o `202`) y una llamada saliente al `8000` desde Linphone/Web (`/vecino`) confirmando video, audio y apertura `#`.
  4. *(Opcional, solo si se necesita IP local fija para administración/Tailscale)*: en el router de Claro hacer una **reserva DHCP por MAC `a4:d5:c2:64:37:11`** (ej. `192.168.1.186`), manteniendo el portero en modo DHCP para que nunca pierda acceso si algún día cambian el router.
- **Protección de estabilidad en el VPS (`138.219.41.163`):**
  - Servicios con arranque automático tras reinicio: `asterisk`, `portero-panel`, `nginx` (`enabled`).
  - Paquete `asterisk` retenido con `apt-mark hold asterisk` para no sobrescribir los módulos compilados.
  - Respaldo de módulos parcheados, fuentes `.c` y `pjsip.conf.stable` en `/root/asterisk-patches-backup/`.
- **Pendiente para próxima sesión (validación en 4G CGNAT):**
  - Se cambió `firewall_policy` en `push/linphone-provisioning-template.xml` de `stun` a `none` (Asterisk ya resuelve el NAT simétrico 4G con `rtp_symmetric=yes` + `rewrite_contact=yes`).
  - Al retomar: probar una llamada `101 -> 8000` desde **Linphone en 4G** (y transición Wi-Fi ↔ 4G) con captura SIP/RTP en vivo en el VPS para confirmar audio y video estables fuera de la red local.

---

### 8. Raspberry Pi Zero 2 W como Puente Tailscale (Acceso Remoto a la Red de Claro)
Permite administrar los porteros (`DS-KD9203-ME6`) de la red de Claro (`192.168.1.0/24`) desde cualquier PC/celular sin abrir puertos ni tocar las cámaras del módem.

1. **Grabar la microSD con Raspberry Pi Imager (`raspberrypi.com/software`):**
   - **Dispositivo:** `Raspberry Pi Zero 2 W`
   - **SO:** `Raspberry Pi OS (other)` → **`Raspberry Pi OS Lite (64-bit)`**
   - **Editar ajustes (*Edit Settings*):**
     - **Hostname:** `portero-bridge`
     - **Usuario/clave:** ej. `admin` + clave segura.
     - **Wi-Fi:** red de Claro (**solo 2.4 GHz**, la Zero 2 W no soporta 5 GHz; país `AR`). *(Si se usa adaptador microUSB-Ethernet en LAN 1, mejor aún).*
     - **Servicios:** activar **SSH** con contraseña.
2. **Primer encendido y conexión SSH:**
   - Alimentar con fuente estable **5V / 2A** cerca del módem de Claro. Esperar ~1–2 minutos.
   - Desde PowerShell: `ssh admin@portero-bridge.local` (o `ssh admin@<IP_LOCAL>`).
3. **Instalación automática en 1 comando (dentro de la Raspberry):**
   ```bash
   curl -fsSL https://raw.githubusercontent.com/navaliente/portero-ip-vps/main/scripts/setup_rpi_tailscale.sh | sudo bash
   ```
   *(Este script activa IP Forwarding, desactiva el ahorro de energía Wi-Fi `power_save off` de forma persistente, instala `arp-scan` y Tailscale, y ejecuta `tailscale up --advertise-routes=192.168.1.0/24 --ssh`.)*
   - Si se prefiere anunciar otra subred (o solo IPs `/32`), pasar la variable: `SUBNET_ROUTES="192.168.1.186/32" curl -fsSL ... | sudo -E bash`.
4. **Aprobar ruta y desactivar vencimiento en Tailscale (`https://login.tailscale.com/admin/machines`):**
   - En `portero-bridge` → menú `...`:
     1. **Edit route settings** → tildar `192.168.1.0/24` → **Save**.
     2. **Disable key expiry** → **CRÍTICO** para que no expire a los 180 días.
5. **Localizar el Portero 1 (MAC `a4:d5:c2:64:37:11`) si está por DHCP:**
   ```bash
   sudo arp-scan --localnet | grep -i "a4:d5:c2:64:37:11"
   ```
   Luego abrir `http://<IP_DEL_PORTERO>` desde cualquier PC con Tailscale encendido.

#### ✅ Estado REAL al 19/12/2026 — `portero-bridge` CONFIGURADA Y LISTA PARA INSTALAR
| Parámetro | Valor |
| :--- | :--- |
| **Equipo / SO** | Raspberry Pi Zero 2 W — Debian 13 Trixie `aarch64` (`6.18.65+rpt-rpi-v8`) |
| **Hostname / Usuario SSH** | `portero-bridge` / `admin` *(clave `<CLAVE_PRIVADA_EN_RESGUARDO>`)* |
| **MAC Wi-Fi (`wlan0`)** | `d8-3a-dd-70-50-85` |
| **Tailscale (`1.106.6`)** | IP **`100.122.17.23`** (`portero-bridge.taile274ea.ts.net`) |
| **Ruta de subred aprobada** | **`192.168.1.0/24`** (`PrimaryRoutes` verificada) |
| **Key expiry / Tailscale SSH** | **Desactivado** (no vence) / **Activado** |
| **Wi-Fi edificio precargado** | **`Claro-Fibra-Porteria`** (2.4 GHz, `autoconnect=yes`, prioridad `10`, `powersave=2` / clave `<CLAVE_PRIVADA_EN_RESGUARDO>`) |
| **Wi-Fi prueba (casa)** | `NAVE WiFi - 2313 2.4G` (`autoconnect=yes`, prioridad `0`) |
| **Servicios habilitados al arranque** | `tailscaled`, `wifi-powersave-off.service`, `IP forwarding`, `iw`, `arp-scan` |
| **Apagado limpio** | Apagada con `sync && sudo poweroff` antes de guardar |

- **Instalación física en el edificio (solo alimentación):**
  - Lleva **únicamente la fuente 5V / 3.0A** enchufada en el puerto **`PWR IN`** (borde derecho). No requiere HDMI, cable de red, USB de datos ni teclado.
  - Ubicarla cerca del módem de Claro (buena señal 2.4 GHz), en lugar seco y ventilado (ideal en cajita plástica, **no** dentro de caja metálica).
  - Si se corta la luz y vuelve, arranca sola y se reconecta a `Claro-Fibra-Porteria` y Tailscale en ~1 minuto.
- **Uso de aplicaciones Hikvision desde la PC por Tailscale:**
  - ✅ **iVMS-4200 (en PC Windows):** **SÍ funciona** agregando cada portero **manualmente por IP** (`192.168.1.x`).
  - ✅ **Web del portero (`http://192.168.1.x`) e ISAPI:** **SÍ funcionan** directo desde Chrome/scripts.
  - ❌ **SADP Tool (descubrimiento automático) / instalar apps en la Pi:** no funciona (el *broadcast* de capa 2 no atraviesa Tailscale, y la Pi es ARM con 415 MB RAM).
  - 💡 **Reemplazo de SADP:** correr `sudo arp-scan --localnet | grep -i a4:d5:c2` dentro de `portero-bridge` para obtener la IP DHCP exacta de cada portero.
  - **Importante en Windows:** tener activada la opción **"Use Tailscale subnets"** en la app de Tailscale de la PC para acceder a `192.168.1.x`.










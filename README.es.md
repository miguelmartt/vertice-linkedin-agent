# vertice-linkedin-agent

[Read in English](README.md)

Agente de LinkedIn que vive en tu VPS como servicio de systemd. Busca novedades de IA y desarrollo, redacta un post con Claude Code, le hace una imagen o un carrusel con tu estilo y te lo manda a Telegram. En tu perfil solo se publica lo que apruebas, en ese momento o a la hora que elijas.

Lo hice para el LinkedIn de [VérticeDev](https://verticedev.es) y lo publico tal cual, con licencia MIT. Escribe en castellano. [Qué cambia en cada versión](CHANGELOG.md).

- **Busca** cada tres horas: modelos en tendencia en Hugging Face, repos recientes que ganan estrellas en GitHub, la portada de Hacker News, los blogs de los laboratorios de IA (OpenAI, Google DeepMind, Google AI, Hugging Face y Mistral) y tus propios repos open source. Si quieres, también tu blog, otros medios y las versiones de los repos que sigas.
- **Redacta** lunes, miércoles y viernes a las 08:30 con Claude Code y tu suscripción, no con la API. Claude elige el tema entre los mejores de cada tipo, lee la página o el README y escribe el post, sin humo y sin inventar cifras.
- **Escribe lo que le pidas**: cuéntale una idea con `/idea`, pégale un enlace o elige un tema de la lista.
- **No suena siempre igual.** Mira tus últimos posts y, si se repite una coletilla, la lista de flechas, la extensión o el diseño de la imagen, el siguiente tiene que cambiarlo.
- **Aprende de ti.** Compara cada borrador con lo que acabaste publicando y se lo enseña a Claude en los siguientes. Con `/estilo` pones reglas fijas.
- **Señala las cifras sin fuente.** Si en el post o en la imagen hay un número que no está en el material, te lo dice antes de que publiques.
- **Hace la imagen o el carrusel.** Claude elige el diseño y escribe lo que pone; una plantilla HTML con tu estilo le da la forma y Chromium sin interfaz la convierte en un PNG de 1080 × 1350 o en un PDF con una hoja por página.
- **Publica una sola vez** con la API oficial de LinkedIn. Si LinkedIn no contesta después de recibir el post, el agente no lo repite: te pregunta si ha salido.

Solo librería estándar de Python (3.9 o superior), SQLite y long polling de Telegram: sin dependencias y sin puertos abiertos.

## Cómo funciona

```
cada 3 h ───── buscar ─ Hugging Face · GitHub · Hacker News · blogs de IA · tus repos → temas puntuados
lun, mié, vie ─ redactar ─ lista corta (o algo tuyo) → Claude elige, escribe y diseña la imagen
              → plantilla HTML → Chromium → PNG o PDF → Telegram, con sus botones
Publicar ───── ahora o a su hora → sube la imagen o el PDF → Posts API → enlace al post
cada día ───── permiso de LinkedIn, un recordatorio si hay un borrador esperando y limpieza
```

La puntuación solo ordena dentro de cada tipo: tendencia en Hugging Face, estrellas al día en GitHub y puntos en Hacker News. Lo que es de IA o de desarrollo pesa más. Claude recibe los tres mejores de cada tipo, tus últimos posts y lo que descartaste, para no repetirse.

De lo tuyo (repos y artículos) hay como mucho un post automático a la semana. Las versiones nuevas y los artículos recientes van primero; después, el repo que lleva más tiempo sin salir. Un mismo repo vuelve pasados dos meses, o dos semanas si tiene una versión nueva, mientras siga siendo público.

## En Telegram

| Comando | Qué hace |
|---|---|
| `/borrador` | Prepara un post ahora |
| `/idea` | Un post sobre algo que le cuentas |
| `/temas` | Lo que ha encontrado: elige un número y lo redacta |
| `/repos` | Escribir sobre uno de tus repos |
| `/cola` | Lo que espera tu decisión y lo programado |
| `/estilo` | Reglas para todos los posts |
| `/recoger` | Buscar novedades ahora |
| `/linkedin` | Conectar o renovar el permiso de LinkedIn |
| `/estado` | Permiso, próximo borrador, temas y uso de Claude |
| `/cancelar` | Olvida la respuesta que estaba esperando |
| `/ayuda` | Todo lo que puedes hacer |

También puedes pegar un enlace, con una indicación al lado («céntrate en el precio»).

Cada borrador llega con sus botones:

| Botón | Qué hace |
|---|---|
| 🚀 Publicar | Lo publica ahora |
| 🕒 Programar | Te ofrece los próximos huecos libres, o la hora que escribas («jueves 10:15») |
| ✏️ Cambios | Le dices qué cambiar, eliges un cambio rápido o le pegas el texto ya corregido. Responder al mensaje del borrador hace lo mismo |
| 🎨 Otra imagen | Otro diseño u otro titular para el mismo texto |
| 📑 Carrusel | El mismo post, contado en un PDF de cinco a ocho páginas |
| 🔀 Otro tema | Busca otro. El borrador se queda hasta que lo tenga |
| ↩️ Versión anterior | Deshace el último cambio |
| 🗑 Descartar | Lo quita, y puedes recuperarlo |

Un borrador automático caduca cuando llega el siguiente, salvo que lo hayas tocado en las últimas 12 horas, y aun así se puede recuperar. Lo que pides tú (una idea, un enlace, un tema o un repo) no caduca.

## Si algo falla

- **LinkedIn no contesta después de recibir el post.** Con el permiso de estas apps se publica, pero no se pueden leer los posts, así que el agente no puede comprobarlo. Te lo pregunta y no lo repite por su cuenta.
- **El servicio se reinicia a mitad de una publicación.** Si ya había salido hacia LinkedIn, te pregunta; si no, te deja reintentarlo.
- **El servicio estaba parado a la hora programada.** Si pasa más de una hora, no lo publica tarde: te pregunta.
- **LinkedIn rechaza la imagen, el carrusel o la tarjeta del enlace.** No sale otra cosa en su lugar: te enseña cómo quedaría el post solo con el texto y te pregunta.
- **Telegram está caído.** Los borradores y las preguntas que no te han llegado se vuelven a mandar cuando vuelve. Si lo único que falta es la imagen, el borrador no se puede publicar hasta que la veas.
- **Claude falla o llega al tope del día.** El borrador que tenías sigue ahí, con sus botones.

## Seguridad

- **Nada se publica sin ti.** Los botones «Publicar» y «Programar» van ligados al texto y a la imagen exactos que tenías delante. Si cambian después, no se publica, y lo que sale es el mismo archivo que has visto, no uno nuevo.
- **Solo tú** puedes usar el bot: tu usuario, en tu chat privado con él.
- **Todo lo de fuera es no fiable.** Las páginas, los README y los feeds se leen como datos, se recortan y nunca se ejecutan. Las URL que llegan de fuera solo se piden si van a una IP pública, también tras cada redirección y al conectar.
- **Claude no tiene herramientas**: sin acceso a archivos, a la red ni a comandos, en una carpeta vacía y solo con su token.
- **La imagen no ejecuta nada.** El texto va escapado en una plantilla propia, con las fuentes dentro de la página y una CSP `default-src 'none'`: sin scripts ni red.
- **Los secretos no salen.** El código de LinkedIn que pegas se borra del chat y los tokens se tapan en el registro y en los errores. La base de datos, que guarda el permiso de LinkedIn, solo la lee el usuario del servicio.
- **Servicio aislado con systemd**: usuario propio, solo escribe en su carpeta de estado y no puede ejecutar nada de ella salvo Claude Code.

El detalle y cómo avisar de un fallo, en [SECURITY.md](SECURITY.md) (en inglés).

## Puesta en marcha

### 1. En tu ordenador

1. **Bot de Telegram.** Crea uno nuevo con @BotFather (no reutilices el de otro agente: Telegram solo deja a un proceso leer sus mensajes). Escríbele en privado y saca tu id de `https://api.telegram.org/bot<TOKEN>/getUpdates` (`message.chat.id`).
2. **Claude Code.** `claude setup-token` genera un token de larga duración de tu suscripción: es `CLAUDE_CODE_OAUTH_TOKEN`. Puedes usar el mismo que en otros agentes.
3. **App de LinkedIn.** En [LinkedIn Developers](https://www.linkedin.com/developers/apps), crea una app (te pide asociarla a una página de empresa tuya). En **Products**, añade «Share on LinkedIn» y «Sign In with LinkedIn using OpenID Connect». En **Auth**, añade la URL de vuelta: cualquier página https tuya, por ejemplo `https://tu-dominio.es/linkedin/callback`. Da igual que dé 404: solo copiarás su dirección. Apunta el Client ID y el Client Secret.

### 2. En el VPS (como root)

Pensado para AlmaLinux 9. En otra distribución con systemd cambia cómo se instala Chromium.

```bash
git clone https://github.com/miguelmartt/vertice-linkedin-agent.git /root/vertice-linkedin-agent
bash /root/vertice-linkedin-agent/deploy/install.sh
dnf install -y epel-release && dnf install -y chromium-headless   # para las imágenes
runuser -u vla -- env HOME=/var/lib/vertice-linkedin-agent bash -c 'curl -fsSL https://claude.ai/install.sh | bash'
nano /etc/vertice-linkedin-agent/env      # tus datos y tokens
bash /root/vertice-linkedin-agent/deploy/install.sh   # comprueba todo y arranca
journalctl -u vertice-linkedin-agent -f
```

### 3. En Telegram

1. `/linkedin`, abre el enlace y acepta.
2. LinkedIn te lleva a tu URL de vuelta. Copia la dirección completa y pégasela al bot: borra tu mensaje y guarda el permiso.
3. `/borrador` para el primer post.

El permiso de LinkedIn dura 60 días y LinkedIn no da renovación automática a estas apps. El agente te avisa a 7 y a 2 días; renovarlo es repetir `/linkedin`.

### Actualizar

```bash
git -C /root/vertice-linkedin-agent pull
bash /root/vertice-linkedin-agent/deploy/install.sh
```

La base de datos se adapta sola y tu configuración no se toca. Claude Code no se actualiza por su cuenta, porque el servicio no puede modificarlo: para ponerlo al día, repite el comando de instalación de arriba (el del `runuser`).

## Configuración

Todo está documentado en [`deploy/env.example`](deploy/env.example). Lo que más se suele cambiar:

| Variable | Para qué |
|---|---|
| `VLA_DRAFT_SCHEDULE` | Cuándo llega un borrador (`mon,wed,fri 08:30`) |
| `VLA_PUBLISH_TIMES` | Horas que ofrece «Programar» (`09:00,13:00,18:00`) |
| `VLA_GITHUB_OWNERS` | Tus usuarios u organizaciones de GitHub |
| `VLA_OWN_FEEDS` | El feed de tu blog: tus artículos también son tema |
| `VLA_WATCH_REPOS` | Repos de otros cuyas versiones nuevas te interesan |
| `VLA_TECH_FEEDS` | Feeds de medios o blogs de tecnología |
| `VLA_CARD_BRAND`, `VLA_SITE_URL` | La marca y la web que salen en la imagen |
| `VLA_LLM_MAX_CALLS_PER_DAY` | Tope diario de llamadas a Claude (15) |
| `VLA_DRY_RUN` | Con `1`, todo funciona igual, pero «Publicar» no llega a LinkedIn |

El logo es `vla/cards/logo.svg`: cámbialo por el tuyo. Los colores y la tipografía están en `vla/cards/card.css` (Geist, licencia OFL). Sin Chromium, o con `VLA_IMAGES=0`, los posts salen con la tarjeta del enlace.

## Línea de órdenes

En el VPS, el instalador deja el atajo `vla`, que ejecuta como el usuario del servicio y con su configuración:

```bash
vla check            # configuración, conexiones y fuentes (--claude: también una llamada real)
vla collect          # busca novedades y enseña los temas en consola, sin Claude ni Telegram
vla draft            # prepara un borrador y lo manda por Telegram
vla status           # estado
```

En tu ordenador, lo mismo con `python -m vla --env-file mi.env <orden>` desde la carpeta del repositorio.

## Límites conocidos

- **Sin métricas.** Leer las visualizaciones y las reacciones de tus posts exige un permiso (`r_member_postAnalytics`) que LinkedIn no da a las apps de autoservicio.
- **La hora la guarda el agente.** La API de LinkedIn no programa posts: si el servicio está parado a esa hora, te pregunta al volver.
- La API no genera la vista previa de los enlaces. Con imagen o carrusel, el enlace va en el texto; sin ellos, el agente monta la tarjeta con el título, la descripción y la imagen de la página (`og:image`), y te la enseña con el borrador.
- El aviso de cifras compara números, no significados: no detecta una cifra real mal explicada ni las escritas con letra. Lee el post antes de publicarlo.
- LinkedIn retira cada versión de su API al año. El agente avisa cuando la de `VLA_LINKEDIN_VERSION` tiene diez meses.
- Un borrador gasta una llamada a Claude, o dos si la primera respuesta no cumple las reglas.
- Sin token, la API de GitHub da 60 peticiones por hora: de sobra para una búsqueda cada tres horas con unos pocos repos.

## Tests

```bash
python -m unittest discover -s tests -t .
```

Sin red ni tokens: usan dobles de Telegram, Claude, Chromium, LinkedIn y las fuentes. Cubren el recorrido completo, cada forma de fallar al publicar, la actualización desde la 0.1.0 y los casos de seguridad. Con `VLA_TEST_CHROMIUM=<ruta de Chromium o Chrome>`, además se pintan de verdad las imágenes y el carrusel. La CI los pasa en Python 3.9, 3.12 y 3.14.

¿Quieres cambiar algo? Empieza por [CONTRIBUTING.md](CONTRIBUTING.md) (en inglés).

## Licencia

[MIT](LICENSE) © 2026 VerticeDev

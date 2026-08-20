# Delta Auto Monitor — Render Setup Guide (Hindi)

## Sabse pehle: aapke screenshot ki 2 asli problems

### 1. Delta API 401 — IP whitelist

Log mein:

```text
ip_not_whitelisted_for_api_key
```

Iska matlab Delta API key Render server ki IP ko allow nahi kar rahi hai.

**Phone ki IP whitelist mat karo.** Render worker ki outbound public IP whitelist karni hai.

Naya code startup par log mein IP dikhayega:

```text
Render outbound public IP appears to be: x.x.x.x
```

Isi IP ko Delta API key ki whitelist mein add karo, agar aapki key par IP restriction enabled hai.

> Agar Render/network plan par outbound IP change hoti hai, permanent whitelist ke liye stable egress IP wala setup chahiye. Code Delta ki IP restriction ko bypass nahi kar sakta.

### 2. Telegram 404 — Not Found

Aapke log mein:

```text
Telegram send failed: 404 Not Found
```

Iska common reason **TELEGRAM_BOT_TOKEN galat/invalid** hai.

Naya code startup par Telegram token ko `getMe` se validate karega. Agar token galat hai to clear message dega aur baar-baar 404 spam nahi karega.

---

# STEP 1 — Delta API key

Delta API key mein:

- `DELTA_API_KEY` = public API key
- `DELTA_API_SECRET` = secret key
- Required order/read permissions enabled honi chahiye.
- Agar IP whitelist enabled hai to **Render outbound IP** add karo.

**Phone/home Wi-Fi IP ko Render deployment ke liye whitelist karna sufficient nahi hai.**

---

# STEP 2 — Telegram

1. Telegram mein `@BotFather` open karo.
2. `/newbot` se bot banao ya existing bot use karo.
3. Bot token copy karo.
4. Bot ko open karke `/start` bhejo.
5. Correct numeric chat ID `TELEGRAM_CHAT_ID` mein set karo.

Render environment variables:

```text
TELEGRAM_BOT_TOKEN=your_real_token
TELEGRAM_CHAT_ID=your_numeric_chat_id
```

---

# STEP 3 — GitHub

Repository mein ye files rakho:

```text
delta_monitor.py
requirements.txt
render.yaml
.env.example
.gitignore
README.md
SETUP_GUIDE_HINDI.md
```

**Real API key/token GitHub par kabhi upload mat karo.**

---

# STEP 4 — Render mein sahi service select karo

Ye application **Web Service nahi**, **Background Worker** hai.

Render mein:

**New → Background Worker**

ya included `render.yaml` ke through Blueprint deploy karo.

Build command:

```text
pip install -r requirements.txt
```

Start command:

```text
python delta_monitor.py
```

Is worker ko port open karne ki zarurat nahi hai. Isliye `No open ports detected` ko web-service error samajhkar port add mat karo.

---

# STEP 5 — Render Environment Variables

Ye set karo:

```text
DELTA_API_KEY=...
DELTA_API_SECRET=...
TELEGRAM_BOT_TOKEN=...
TELEGRAM_CHAT_ID=...
DELTA_BASE_URL=https://api.india.delta.exchange
DRY_RUN=true
POLL_SECONDS=15
REQUEST_TIMEOUT_SECONDS=20
TELEGRAM_POLL_SECONDS=3
API_ERROR_BACKOFF_SECONDS=300
SHOW_EGRESS_IP=true
LOG_LEVEL=INFO
```

`DRY_RUN=true` ko testing complete hone tak mat badlo.

---

# STEP 6 — Deploy ke baad log check karo

Successful startup mein kuch aisa dikhega:

```text
Delta monitor started. Mode: DRY RUN
```

Aur agar egress-IP lookup successful hai:

```text
Render outbound public IP appears to be: x.x.x.x
```

### Agar Delta 401 aaye

```text
Delta API IP whitelist blocked the Render server.
```

To code sahi chal raha hai; Delta API key mein Render ki required outbound IP allow karni hai.

### Agar Telegram 404 aaye

```text
Invalid TELEGRAM_BOT_TOKEN
```

To Render Environment mein Telegram bot token replace karo.

---

# STEP 7 — Live cancellation se pehle

Pehle:

```text
DRY_RUN=true
```

mein test karo.

Jab order detection, TP detection aur Telegram sab correct ho jaye tabhi:

```text
DRY_RUN=false
```

karna.

---

## Important

Naya code API/IP error ko hide nahi karta. Error ka exact reason log mein clear karega aur unnecessary repeated requests/Telegram messages ko backoff karega.

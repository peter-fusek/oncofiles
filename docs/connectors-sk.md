# Pripojenie AI asistenta k Zdravomatu

Zdravomat je vzdialený MCP server na adrese:

```
https://zdravomat.sk/mcp
```

Je to slovenská verzia služby Oncofiles (rovnaký server, rovnaké údaje). Anglický návod: [connectors.md](connectors.md).

Každý asistent sa prihlasuje tým Google účtom, ktorý je v Zdravomate opatrovateľom pacienta. Konektor ukazuje len nástroje pre používateľa: čítanie dokumentov, laboratórne hodnoty, časovú os a vaše vlastné opravy. Nástroje na údržbu (opakované spracovanie, nové OCR, doplnenia) v konektore nie sú.

## Ako funguje prihlásenie (všetci asistenti)

1. Asistent otvorí prihlasovaciu stránku Zdravomatu na zdravomat.sk.
2. Ak nie ste prihlásení, najprv sa prihlásite cez Google. Potom sa vrátite na tú istú stránku.
3. Stránka so súhlasom ukáže, ktorá aplikácia žiada o prístup, kam vás vráti a pod akým účtom ste prihlásení. Skontrolujte, že je to aplikácia, ktorú pridávate, a povoľte ju.

Google pri prihlásení zatiaľ ukazuje upozornenie, že aplikáciu neoveril, a názov oncofiles.com. Kliknite na „Advanced“ (Rozšírené) a potom na „Go to oncofiles.com (unsafe)“.

Prijímajú sa len známe návratové adresy: Claude (claude.ai, claude.com), ChatGPT (chatgpt.com, chat.openai.com) a aplikácie na vašom počítači (Claude Code, Claude Desktop). Aplikácia, ktorá sa nazýva podľa Claude, ChatGPT, Zdravomatu alebo Oncofiles, ale vracia vás inam, je odmietnutá.

## Claude.ai

1. Otvorte **Settings → Connectors → Add custom connector**.
2. Názov: `Zdravomat`. URL: `https://zdravomat.sk/mcp`.
3. Kliknite na **Connect** a prihláste sa podľa postupu vyššie.

### Po aktualizácii: obnovte zoznam nástrojov

Claude.ai si drží vlastnú kópiu zoznamu nástrojov konektora. Keď Zdravomat pridá alebo premenuje nástroje, kópia môže byť zastaraná. Nástroj potom existuje, ale Claude ho nevie zavolať.

Otvorte **Settings → Connectors → Zdravomat → `…` → Refresh tools list**. Hlásenie „Tools list refreshed“ to potvrdí. Konektor netreba odpájať.

## ChatGPT

Pripravujeme: toto pripojenie sme na súčasnom serveri ešte znova neoverili, preto ho neuvádzame ako funkčné. Plánovaný postup:

1. Zapnite Developer mode v **Settings → Apps & Connectors → Advanced settings**.
2. Vytvorte konektor s URL `https://zdravomat.sk/mcp` a overením OAuth.
3. Prihláste sa podľa postupu vyššie.

## Claude Code

```bash
claude mcp add --transport http zdravomat https://zdravomat.sk/mcp
```

Potom v Claude Code spustite `/mcp` a vyberte Zdravomat na prihlásenie. Prehliadač vás vráti na lokálnu adresu na vašom počítači, čo je povolené.

## Claude Desktop

Claude Desktop používa konektory vášho účtu Claude. Zdravomat pridajte raz, v Claude.ai alebo v Desktope cez **Settings → Connectors**, a objaví sa v oboch.

## Riešenie problémov

- **Nástroj existuje, ale Claude ho nevie zavolať.** Obnovte zoznam nástrojov (pozri vyššie).
- **„Sign in required“ alebo chyba overenia.** Pripojte konektor znova; prihlasovacia stránka sa otvorí sama. Ak staršie pripojenie stále zlyháva, konektor odstráňte a pridajte znova.
- **Nesprávny účet alebo nevidno pacienta.** Ste prihlásení účtom, ktorý nie je opatrovateľom pacienta. Odhláste sa, prihláste sa účtom opatrovateľa (napríklad `opatrovatel@example.test`) a pripojte sa znova.
- **V odpovediach chýbajú nové dokumenty.** Nové dokumenty sa najprv čítajú na serveri, čo môže trvať niekoľko minút na stranu. Prehľad ukazuje, ktoré dokumenty sa ešte spracúvajú.

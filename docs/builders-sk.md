# Zdravomat pre tvorcov

Aktualizované 2026-12-13

Zdravomat (po anglicky Oncofiles) drží zdravotné záznamy vás a vašej rodiny: dokumenty vo vašom Google Drive a hodnoty z nich, každú s dokumentom a stranou, z ktorej je. Ak si nad nimi chcete postaviť vlastný nástroj, napríklad prehľad v Claude alebo skript, pripájate sa cez MCP server. Táto stránka opisuje len to, čo funguje dnes.

## Adresa MCP servera

- `https://zdravomat.sk/mcp` (Zdravomat, po slovensky)
- `https://oncofiles.com/mcp` (Oncofiles, po anglicky)

Je to ten istý server s tými istými údajmi a nástrojmi. Prenos je streamable HTTP. Konektor ponúka 83 nástrojov ([zoznam nástrojov](https://github.com/peter-fusek/oncofiles/blob/main/docs/mcp-reference.md)); nástroje na údržbu v ňom nie sú. Bez prihlásenia server odpovie len na `tools/list`, takže zoznam nástrojov si viete pozrieť vopred.

## Prihlásenie

- **Claude.ai a ChatGPT:** OAuth. Pridajte vlastný konektor s adresou vyššie a prihláste sa Google účtom, ktorý je opatrovateľom pacienta. Stránka so súhlasom ukáže, ktorá aplikácia žiada o prístup, kam vás vráti a pod akým účtom ste prihlásení. Prijímajú sa len známe návratové adresy (claude.ai, claude.com, chatgpt.com, chat.openai.com).
- **Claude Code a iné aplikácie na vašom počítači:** OAuth s návratom na lokálnu adresu vo vašom počítači. Príkaz: `claude mcp add --transport http zdravomat https://zdravomat.sk/mcp`, potom v Claude Code `/mcp` a prihlásenie v prehliadači.
- **Klienty bez OAuth:** prístupový token pacienta. Vytvoríte ho v [prehľade](https://oncofiles.com/dashboard?lang=sk) v okne „Pripojiť AI“ a posielate ako `Authorization: Bearer <token>`. Jeden token platí pre jedného pacienta. Narábajte s ním ako s heslom; ak unikne, napíšte nám a zrušíme ho.
- **Prístup len na čítanie:** človek, ktorému opatrovateľ dal prístup len na čítanie a povolil mu vlastný AI konektor, môže volať len nástroje označené `viewer`.

Čo si asistent prečíta, ide k jeho poskytovateľovi (napríklad Anthropic alebo OpenAI) pod vaším účtom u neho. Keď zdieľate niečo, čo ste postavili, zdieľajte kód, nikdy nie výsledky do neho vložené.

## Čo čítate

- **Stabilný identifikátor hodnoty.** Každá hodnota má stabilný identifikátor, UUID (`id` v `dashboard_feed`, `fact_id` v `source_ref`). Ostáva rovnaké, keď sa dokument prečíta znova; oprava si ho ponechá a zvýši `version_id`. Ukladajte si tento identifikátor, nie číslo riadka.
- **Stav overenia.** `verification` je `machine` (hodnota bola overená strojom voči textu svojej strany), `unverified`, `verified` (potvrdil ju človek) alebo `corrected` (opravil ju človek). Pribudnúť môžu aj ďalšie stavy, preto vedľa hodnoty vždy zobrazte `verification_label`. Záznam, ktorý zadal asistent, je označený „zadané asistentom, neoverené“.
- **Odkaz na zdroj.** `source_ref` pri hodnotách a dokumentoch: `document_id`, `fact_id`, `page`, `evidence` (vytlačený text), `label`, `date` s `date_kind` a `date_precision`, `verification`, `drive_url` (originál v Google Drive pacienta) a `dashboard_url` (dokument v Zdravomate). `drive_url` ukážte ako „Zobraziť originál“, `dashboard_url` ako „Otvoriť v Zdravomate“.
- **Všetky hodnoty po stranách.** `dashboard_feed` vracia najviac 1000 hodnôt na stranu (`limit` najviac 2000); strana skončí aj pri približne 140 kB. Opakujte s `cursor` = `next_cursor`, kým nie je `null`; `since` vráti len novšie hodnoty. Hodnotu vytlačenú dvakrát dostanete raz, skryté sú v `duplicates`. Referenčný rozsah je vždy taký, aký vytlačilo laboratórium (`ref_source`).
- **Text dokumentu.** `document_text` vráti uložený text strany, aby ste si hodnotu vedeli overiť.

## Limity

- najviac 120 volaní nástrojov za minútu na jeden token alebo prihlásenie,
- najviac 4 súbežné požiadavky na jeden prihlásený účet,
- najviac 500 dokumentov na pacienta,
- nové dokumenty sa najprv čítajú na našom serveri, čo trvá niekoľko minút na stranu; prehľad ukazuje, čo sa ešte spracúva,
- Claude.ai si drží vlastnú kópiu zoznamu nástrojov; po zmene ju obnovíte cez Settings → Connectors → Zdravomat → `…` → Refresh tools list.

## Čo agent nikdy nedokončí

Tieto úkony menia, kto sa dostane k záznamom, alebo ich mažú. Žiadny nástroj konektora ich nedokončí:

| Úkon | Kto ho urobí |
| --- | --- |
| Vytvoriť prístupový token pre klienta bez prihlásenia | človek, prihlásený, v prehľade |
| Zrušiť prístupový token | správca služby, na žiadosť človeka |
| Vytvoriť alebo zrušiť kľúč na import zo zariadenia | človek, prihlásený, v prehľade |
| Pozvať niekoho, zmeniť alebo ukončiť jeho prístup, prijať pozvánku | človek, prihlásený, v prehľade |
| Vytvoriť, predĺžiť alebo zrušiť odkaz len na čítanie | človek, prihlásený, v prehľade |
| Pripojiť priečinok na Google Drive | človek, prihlásený, v prehľade |
| Odpojiť Google Drive | človek, prihlásený, v prehľade |
| Vymazať údaje pacienta | správca služby, na žiadosť človeka |
| Potvrdiť alebo opraviť záznam, ktorý zadal asistent | zatiaľ nikto: záznam zostáva označený ako zadaný asistentom, neoverený |

Nástroje, ktoré zapisujú, majú v zozname `read-only: no` a väčšina klientov sa pred nimi pýta. Záznam, ktorý pridá asistent, ostáva neoverený.

## Kedy Zdravomat nie je správna voľba

- **Potrebujete výklad výsledkov.** Zdravomat nestanovuje diagnózy, nenavrhuje liečbu a výsledky nevykladá. Vracia hodnoty tak, ako sú vytlačené, s ich zdrojom.
- **Potrebujete zdravotnícku pomôcku.** Zdravomat nie je zdravotnícka pomôcka a nenahrádza lekára.
- **Vaša aplikácia pracuje so záznamami iných ľudí.** Zdravomat je pre vaše vlastné záznamy a záznamy vašej rodiny, ku ktorým sa prihlasuje ich opatrovateľ. Nie je pre ambulancie, klinické štúdie ani služby, ktoré zbierajú pacientov.
- **Potrebujete REST API.** Rozhraním je MCP; verejné REST API nie je.

## Odkazy

- [Zoznam nástrojov (generovaný z kódu)](https://github.com/peter-fusek/oncofiles/blob/main/docs/mcp-reference.md)
- [Pripojenie AI asistenta](https://github.com/peter-fusek/oncofiles/blob/main/docs/connectors-sk.md)
- [Zdrojový kód (MIT)](https://github.com/peter-fusek/oncofiles)

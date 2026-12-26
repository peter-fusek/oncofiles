"""Guide: records from EZK (the Slovak national health record) into Zdravomat (#1248).

A page pair in ``site_lang.PAGES``: ``/navody/ezk`` (Slovak, Zdravomat) and
``/guides/ezk`` (English, Oncofiles), served by the two routes in ``server.py``
with the topic-page shell (``server._topic_page_html``).

EZK has no interface for patient apps and takes no uploads: this guide is the
manual path (sign in on npz.sk, open a record, print it to PDF, hand the PDF
over). Rules for the copy (#722, #1248): never claim an EZK integration or
"interoperability with EHR systems"; describe the portal only as NCZI's public
pages and user guide describe it (the menu names may change, so the guide says
what to look for, not where to click); practical copy, no slogans. Examples use
invented values only. Lock tests: ``tests/test_1248_ezk_guide.py``.
"""

from __future__ import annotations

SK_PATH = "/navody/ezk"
EN_PATH = "/guides/ezk"

# Comparison table + step list, on top of the topic-page CSS.
EXTRA_CSS = """
  ol.steps { margin:0 0 1.5rem 1.25rem; color:var(--text-muted); }
  ol.steps li { margin-bottom:0.6rem; }
  .compare-wrap { overflow-x:auto; margin:1.25rem 0 2rem; }
  .compare { width:100%; border-collapse:collapse; font-size:0.95rem;
    border:1px solid var(--border); }
  .compare th, .compare td { padding:0.7rem 0.85rem; text-align:left;
    border-bottom:1px solid var(--border); vertical-align:top; color:var(--text-muted); }
  .compare th { background:var(--surface); font-weight:700; color:var(--text);
    font-size:0.85rem; }
  .compare td:first-child { font-weight:700; color:var(--text); }
  .note { background:var(--surface); border:1px solid var(--border); border-radius:14px;
    padding:1rem 1.25rem; margin:1.5rem 0; }
  .note p { margin:0; }
  h3 { font-family:'Outfit','DM Sans',sans-serif; font-weight:700; font-size:1.1rem;
    margin:1.5rem 0 0.5rem; color:var(--text); }
"""

TITLE = {
    "sk": "Ako dostať záznamy z EZK do Zdravomatu — návod",
    "en": "How to get your records from EZK into Oncofiles — guide",
}

DESCRIPTION = {
    "sk": (
        "Návod krok za krokom: prihlásenie na npz.sk, ktoré záznamy v elektronickej "
        "zdravotnej knižke otvoriť, ako ich uložiť do PDF a ako ich dať Zdravomatu: "
        "cez Google Drive, nahraním v Zdravomate alebo e-mailom."
    ),
    "en": (
        "Step by step: sign in on npz.sk, which records of the Slovak electronic "
        "health record (EZK) to open, how to save them as PDF and how to hand them "
        "to Oncofiles: through Google Drive, an upload in the dashboard or by e-mail."
    ),
}

BODY_SK = """
<h1>Ako dostať záznamy z EZK do Zdravomatu</h1>
<p class="intro">Elektronická zdravotná knižka (EZK) na Národnom portáli zdravia
npz.sk ukazuje, čo o vás zapísali lekári. Záznamy si v nej viete pozrieť, ale
tlačidlo na stiahnutie PDF v nej nie je a do inej aplikácie sa samy nestiahnu.
Tento návod ukazuje ručnú cestu: stránku záznamu uložíte cez tlač v prehliadači do
PDF a PDF dáte Zdravomatu. Detail záznamu s jedným dátumom (vyšetrenie, výsledok
testu) Zdravomat zaradí sám.
Zoznam s mnohými dátumami (očkovací preukaz, recepty, pacientsky sumár) Zdravomat zvyčajne
zaradí podľa dátumu a času tlače, ak ich prehliadač vytlačil na každú stranu: v nastaveniach
tlače nechajte zapnuté Hlavičky a päty. Inak taký súbor čaká na vaše potvrdenie.</p>

<div class="note"><p><strong>Zdravomat nie je napojený na EZK.</strong> Do EZK sa
neprihlasuje za vás, nič z nej nesťahuje a nič do nej nezapisuje. Prihlasujete sa
vy, na stránke štátu, a do Zdravomatu idú len PDF, ktoré mu sami pošlete.</p></div>

<h2>1. Prihláste sa na npz.sk</h2>
<ol class="steps">
<li>Otvorte <a href="https://www.npz.sk/" rel="noreferrer noopener">www.npz.sk</a>
a zvoľte odkaz <strong>Moja zdravotná knižka</strong>. Otvorí sa aplikácia
<strong>Elektronická zdravotná knižka</strong> na adrese ezko.npz.sk.</li>
<li>Portál vás pošle na prihlásenie cez slovensko.sk. Do EZK sa prihlasujete ako
fyzická osoba (nie za firmu).</li>
<li>Vyberte spôsob prihlásenia, ktorý tam slovensko.sk ponúka: občiansky preukaz
s čipom (eID) a čítačkou kariet, s nainštalovanou Aplikáciou pre eID a vaším
bezpečnostným osobným kódom (BOK), alebo prihlásenie mobilom cez aplikáciu
Slovensko v mobile, ak ho máte aktivované. Ponuka sa môže meniť; platí to, čo
uvidíte na slovensko.sk.</li>
</ol>
<p>Prihlásenie platí obmedzený čas. Ak vás portál odhlási, prihláste sa znova.</p>

<h2>2. Otvorte záznamy, ktoré chcete mať u seba</h2>
<p>V hornej ponuke sú položky Výber EZKO, Moje záznamy, Správa súhlasov, Plánovač
a Schránka správ. Vo vašej vlastnej EZKO sú záložky Osoba, Sumár, Očkovania,
Liečba, Lab. vyšetrenia, Vyšetrenia, Recepty, Voľnopred. lieky a Dopĺň.
informácie.</p>
<p>Zoznamy fungujú všade rovnako: riadok označíte jeho prepínačom (krúžkom) a pod
zoznamom stlačíte <strong>Detail</strong>.</p>
<ul>
<li><strong>Vyšetrenia</strong> (správy z ambulancie alebo z nemocnice): riadok →
Detail. Text správy je v časti Popis vyšetrenia; niektoré záznamy sú
prázdne.</li>
<li><strong>Lab. vyšetrenia</strong> (výsledky z laboratória, ak ich poslalo do
EZK): riadok → Detail, potom pod Výsledky testov riadok → Detail pre každý test.
Treba dva druhy stránok, pozri nižšie.</li>
<li><strong>Očkovania</strong>: riadok → Detail pre jedno očkovanie.</li>
<li><strong>Recepty</strong>: predpísané lieky.</li>
<li><strong>Sumár</strong> (pacientsky sumár): základné údaje o vašom zdravotnom
stave, ktoré vidí váš všeobecný lekár a záchranári. Jeho časti sú zbalené: pred
tlačou ich rozbaľte.</li>
</ul>

<h3>Laboratórny výsledok: detail vyšetrenia a detail každého testu</h3>
<p>Detail laboratórneho vyšetrenia ukazuje laboratórium, dátum odberu a len
<strong>názvy</strong> testov. Hodnoty (s jednotkou, referenčným rozsahom a kódom
LOINC) sú na samostatnej stránke každého testu: pod <strong>Výsledky testov</strong>
označte riadok a stlačte Detail. Uložte preto detail vyšetrenia a k nemu detail
každého testu, ktorý chcete mať. Pošlite ich spolu: stránka testu sama neuvádza
laboratórium, to je len na detaile vyšetrenia.</p>

<h3>Zoznamy: Očkovania, Recepty, Sumár</h3>
<p>Tieto stránky obsahujú veľa záznamov s rôznymi dátumami. Zoznam s mnohými dátumami
(očkovací preukaz, recepty, pacientsky sumár) Zdravomat zvyčajne
zaradí podľa dátumu a času tlače, ak ich prehliadač vytlačil na každú stranu: v nastaveniach
tlače nechajte zapnuté Hlavičky a päty. Inak taký súbor čaká na vaše potvrdenie. Nájdete ho
v Zdravomate pod dlaždicou Vyžaduje pozornosť. Ak portál pri zázname ponúka jeho detail
(napríklad detail jedného očkovania: Očkovania → riadok → Detail), uložte radšej
ten: má jeden dátum.</p>

<h2>3. Uložte záznam do PDF</h2>
<ol class="steps">
<li>Otvorte detail záznamu tak, aby bol na obrazovke celý. V Sumári najprv
rozbaľte všetky časti.</li>
<li>EZK nemá vlastné tlačidlo na PDF. Stlačte Ctrl+P (na Macu Cmd+P), alebo
v prehliadači zvoľte Tlačiť.</li>
<li>Ako tlačiareň zvoľte <strong>Uložiť ako PDF</strong> a súbor uložte.</li>
</ol>
<p>Na tablete alebo mobile s Androidom: v Chrome otvorte ponuku (tri bodky), ťuknite
na Zdieľať, potom na Tlačiť a ako tlačiareň zvoľte Uložiť ako PDF. Na iPade alebo
iPhone: ťuknite na Zdieľať, potom na Tlačiť; v náhľade tlače znova ťuknite na
Zdieľať a zvoľte Uložiť do Súborov.</p>
<p>Najlepšie je jeden záznam do jedného PDF; pri laboratórnom výsledku jedno PDF
pre detail vyšetrenia a jedno pre každý test. Názov súboru môže byť napríklad
<code>2027-03-15 kontrola.pdf</code>; Zdravomat ho aj tak premenuje podľa dátumu
a druhu dokumentu, ktoré nájde v texte.</p>

<h2>4. Dajte PDF Zdravomatu</h2>
<p>Vyberte si jeden z troch spôsobov. Všetky vedú na to isté miesto.</p>
<h3>Priečinok na Google Drive</h3>
<p>Ak máte pripojený priečinok, presuňte PDF do jeho priečinka 00-inbox. Zdravomat
sa do priečinka pozrie zhruba každé 2 minúty.</p>
<h3>Nahranie v Zdravomate</h3>
<p>Po prihlásení do <a href="/dashboard">Zdravomatu</a> zvoľte Nahrať súbory a vyberte
PDF.</p>
<h3>E-mailom</h3>
<p>V Zdravomate nájdete súkromnú adresu na dokumenty, napríklad
<code>meno-abc123@docs.example.test</code> (vaša bude iná). PDF pošlite ako prílohu
zo svojej adresy, ktorou sa prihlasujete, s touto adresou v poli Komu alebo Kópia
(nie v Skrytej kópii).</p>

<h2>Čo sa stane potom</h2>
<p>PDF prečíta lokálny model na našom serveri v EÚ (Slovensko), rovnako ako každý
iný dokument. Detail záznamu s jedným dátumom dostane jednotný názov a zaradí sa
podľa druhu a dátumu; z laboratórnych výsledkov sa vytiahnu hodnoty s odkazom na
stranu a riadok, z ktorého sú. Zoznam s mnohými dátumami, ktorý sa nezaradí podľa dátumu
tlače, a dokument, pri ktorom niečo nesedí, čakajú na vaše potvrdenie v Zdravomate.</p>
<p>Ten istý výsledok máte niekedy dvakrát: raz ako PDF z laboratória a raz z EZK.
Stačí poslať jeden z nich.</p>

<h2>EZK a Zdravomat: čo robí ktoré</h2>
<div class="compare-wrap">
<table class="compare">
<thead><tr><th scope="col"></th><th scope="col">EZK (npz.sk)</th>
<th scope="col">Zdravomat</th></tr></thead>
<tbody>
<tr><td>Čo v nej je</td><td>Čo zapísali lekári a laboratóriá do štátneho
systému.</td><td>Vaša vlastná kópia: aj papierové správy, staršie výsledky,
výsledky zo súkromných laboratórií.</td></tr>
<tr><td>Kto do nej píše</td><td>Lekári a zdravotnícke zariadenia. Vy nič
nenahráte.</td><td>Vy: priečinok na Google Drive, nahranie alebo e-mail.</td></tr>
<tr><td>Ako sa dostať k údajom</td><td>Pozrieť na portáli; stránku uložíte do PDF
cez tlač v prehliadači.</td><td>
Originály a prepisy vo vašom Google Drive, hodnoty na jednej časovej osi,
otázky asistentovi s odkazom na zdroj.</td></tr>
<tr><td>Prepojenie</td><td colspan="2">Žiadne. Medzi EZK a Zdravomatom nejde nič
automaticky; prenášate len PDF, ktoré sami uložíte.</td></tr>
</tbody>
</table>
</div>

<h2>Časté otázky</h2>
<h3>Viete moje údaje z EZK stiahnuť automaticky?</h3>
<p>Nie. EZK nemá rozhranie, cez ktoré by si ich mohla pacientska aplikácia
stiahnuť, a my sa za vás na npz.sk neprihlasujeme. Jediná cesta je táto ručná:
záznam uložiť do PDF a poslať ho Zdravomatu.</p>
<h3>Zaradí sa každé uložené PDF samo?</h3>
<p>Nie každé. Detail vyšetrenia, správy alebo testu má jeden dátum a Zdravomat ho
zaradí sám. Zoznam s mnohými dátumami (očkovací preukaz, recepty, pacientsky sumár)
Zdravomat zvyčajne
zaradí podľa dátumu a času tlače, ak ich prehliadač vytlačil na každú stranu: v nastaveniach
tlače nechajte zapnuté Hlavičky a päty. Inak taký súbor čaká na vaše potvrdenie.</p>
<h3>Zapíše Zdravomat niečo do mojej EZK?</h3>
<p>Nie. Zdravomat do EZK nič nezapisuje a oficiálnu zdravotnú dokumentáciu
nemení.</p>
<h3>Musím prenášať všetko?</h3>
<p>Nie. Začnite tým, čo potrebujete na najbližšiu kontrolu, napríklad posledné
výsledky krvi a poslednú správu. Ďalšie môžete pridávať postupne.</p>

<p>Zdravomat nenahrádza lekára, nestanovuje diagnózy a nenavrhuje liečbu.</p>
<a class="cta" href="/dashboard">Prihlásiť sa a pridať PDF &rarr;</a>
<p style="margin-top:1rem; font-size:0.875rem;"><a href="/demo">Pozrieť ukážku
s vymyslenou pacientkou</a></p>
"""

BODY_EN = """
<h1>How to get your records from EZK into Oncofiles</h1>
<p class="intro">The Slovak electronic health record (EZK, elektronická zdravotná
knižka) on the National Health Portal npz.sk shows what doctors wrote about you.
You can view the records there, but EZK has no button to download a PDF and the
records do not move into another app by themselves. This guide shows the manual
path: save a record's page as PDF through your browser's print and hand the PDF
to Oncofiles. The detail of a record with one date (an examination, a test
result) is filed by Oncofiles on its own.
A list with many dates (vaccination card, prescriptions, patient summary) is usually
filed by its print date and time when the browser printed them on every page: keep Headers
and footers on in the print settings. Otherwise such a file waits for your confirmation.</p>

<div class="note"><p><strong>Oncofiles is not connected to EZK.</strong> It does
not sign in for you, downloads nothing from it and writes nothing into it. You
sign in yourself, on the state's website, and only the PDFs you send reach
Oncofiles.</p></div>

<h2>1. Sign in on npz.sk</h2>
<ol class="steps">
<li>Open <a href="https://www.npz.sk/" rel="noreferrer noopener">www.npz.sk</a>
and choose the link <strong>Moja zdravotná knižka</strong> (My health record).
This opens the app <strong>Elektronická zdravotná knižka</strong> at
ezko.npz.sk.</li>
<li>The portal sends you to sign in through slovensko.sk. You sign in to EZK as a
natural person (not on behalf of a company).</li>
<li>Pick a sign-in method that slovensko.sk offers there: the ID card with a chip
(eID) and a card reader, with the eID application installed and your security
code (BOK), or signing in with your phone through the Slovensko v mobile app if
you have activated it. The options can change; what slovensko.sk shows you is
what counts.</li>
</ol>
<p>A sign-in lasts a limited time. If the portal signs you out, sign in again.</p>

<h2>2. Open the records you want to keep</h2>
<p>The portal is in Slovak. The top menu has Výber EZKO, Moje záznamy, Správa
súhlasov, Plánovač and Schránka správ. Your own EZKO has the tabs Osoba (person),
Sumár (summary), Očkovania (vaccinations), Liečba (treatment), Lab. vyšetrenia
(lab examinations), Vyšetrenia (examinations), Recepty (prescriptions),
Voľnopred. lieky (over-the-counter medicines) and Dopĺň. informácie (additional
information).</p>
<p>Lists work the same way everywhere: select a row with its radio button, then
press <strong>Detail</strong> under the list.</p>
<ul>
<li><strong>Vyšetrenia</strong> (reports from an outpatient clinic or a
hospital): row → Detail. The report text is under Popis vyšetrenia (description
of the examination); some records are empty.</li>
<li><strong>Lab. vyšetrenia</strong> (laboratory results, where the laboratory
sent them to EZK): row → Detail, then under Výsledky testov row → Detail for each
test. This takes two kinds of pages, see below.</li>
<li><strong>Očkovania</strong>: row → Detail for one vaccination.</li>
<li><strong>Recepty</strong>: prescribed medicines.</li>
<li><strong>Sumár</strong> (patient summary): basic data about your health that
your general practitioner and the emergency services see. Its sections are
collapsed: expand them before printing.</li>
</ul>

<h3>A lab result: the examination detail and each test's detail</h3>
<p>The detail of a lab examination shows the laboratory, the sample date and only
the <strong>names</strong> of the tests. The values (with unit, reference range
and LOINC code) are on each test's own page: under <strong>Výsledky
testov</strong> (test results) select a row and press Detail. So save the examination detail
and, with it, the detail of each test you care about. Send them together: a test
page does not name the laboratory, only the examination detail does.</p>

<h3>Lists: Očkovania, Recepty, Sumár</h3>
<p>These pages hold many entries with different dates. A list with many dates
(vaccination card, prescriptions, patient summary) is usually
filed by its print date and time when the browser printed them on every page: keep Headers
and footers on in the print settings. Otherwise such a file waits for your
confirmation. You find it in
the dashboard under the Needs attention tile. Where the portal offers
an entry's detail (for example the detail of one vaccination: Očkovania → row →
Detail), save that instead: it has one date.</p>

<h2>3. Save the record as PDF</h2>
<ol class="steps">
<li>Open the record's detail so that all of it is on the screen. In Sumár,
expand every section first.</li>
<li>EZK has no PDF button of its own. Press Ctrl+P (Cmd+P on a Mac), or choose
Print in your browser.</li>
<li>As the printer, choose <strong>Save as PDF</strong> and save the file.</li>
</ol>
<p>On an Android tablet or phone: in Chrome open the menu (three dots), tap Share,
then Print, and choose Save as PDF as the printer. On an iPad or iPhone: tap
Share, then Print; in the print preview tap Share again and choose Save to
Files.</p>
<p>One record per PDF works best; for a lab result, one PDF for the examination
detail and one for each test. The file name can be, for example,
<code>2027-03-15 checkup.pdf</code>; Oncofiles renames it anyway by the date and
the kind of document it finds in the text.</p>

<h2>4. Hand the PDF to Oncofiles</h2>
<p>Pick one of three ways. They all lead to the same place.</p>
<h3>Google Drive folder</h3>
<p>If you have connected a folder, move the PDF into its 00-inbox folder. Oncofiles
checks the folder about every 2 minutes.</p>
<h3>Upload in the dashboard</h3>
<p>Sign in to the <a href="/dashboard">dashboard</a>, choose Upload files and pick
the PDF.</p>
<h3>By e-mail</h3>
<p>The dashboard shows your private address for documents, for example
<code>name-abc123@docs.example.test</code> (yours will differ). Send the PDF as an
attachment from the address you sign in with, with that address in To or Cc (not
Bcc).</p>

<h2>What happens next</h2>
<p>A local model on our own server in the EU (Slovakia) reads the PDF, like any
other document. The detail of a record with one date gets a standard name and is
filed by kind and date; lab values are taken out with a link to the page and line
they come from. A list with many dates that is not filed by its print date, and a
document where something does not add up, wait for your confirmation in the
dashboard.</p>
<p>Sometimes you have the same result twice: once as the laboratory's own PDF and
once from EZK. Sending one of them is enough.</p>

<h2>EZK and Oncofiles: what each one does</h2>
<div class="compare-wrap">
<table class="compare">
<thead><tr><th scope="col"></th><th scope="col">EZK (npz.sk)</th>
<th scope="col">Oncofiles</th></tr></thead>
<tbody>
<tr><td>What it holds</td><td>What doctors and laboratories wrote into the state
system.</td><td>Your own copy: paper reports too, older results, results from
private laboratories.</td></tr>
<tr><td>Who writes into it</td><td>Doctors and health care providers. You cannot
upload anything.</td><td>You: a Google Drive folder, an upload or an
e-mail.</td></tr>
<tr><td>How you use the data</td><td>View on the portal; save a page as PDF
through your browser's print.</td><td>
Originals and transcripts in your Google Drive, values on one timeline, questions
to an assistant with a link to the source.</td></tr>
<tr><td>Connection</td><td colspan="2">None. Nothing moves between EZK and
Oncofiles automatically; you only carry over PDFs you save yourself.</td></tr>
</tbody>
</table>
</div>

<h2>Frequently asked questions</h2>
<h3>Can you pull my data from EZK automatically?</h3>
<p>No. EZK has no interface through which a patient app could download it, and we
do not sign in to npz.sk for you. The only way is this manual one: save the
record as PDF and send it to Oncofiles.</p>
<h3>Is every saved PDF filed on its own?</h3>
<p>Not every one. The detail of an examination, a report or a test has one date,
and Oncofiles files it on its own. A list with many dates (vaccination card,
prescriptions, patient summary) is usually
filed by its print date and time when the browser printed them on every page: keep Headers
and footers on in the print settings. Otherwise such a file waits for your confirmation.</p>
<h3>Does Oncofiles write anything into my EZK?</h3>
<p>No. Oncofiles writes nothing into EZK and does not change official health
records.</p>
<h3>Do I have to carry over everything?</h3>
<p>No. Start with what you need for the next appointment, for example the latest
blood results and the latest report. You can add more over time.</p>

<p>Oncofiles does not replace your doctor, does not diagnose and does not propose
treatment.</p>
<a class="cta" href="/dashboard">Sign in and add a PDF &rarr;</a>
<p style="margin-top:1rem; font-size:0.875rem;"><a href="/demo">See the demo with
an invented patient</a></p>
"""

BODY = {"sk": BODY_SK, "en": BODY_EN}

#!/usr/bin/env python3
"""Wie keek wat: toont wie een titel aanvroeg (Overseerr) en wie hem keek (Tautulli).

Met Radarr en Sonarr erbij kan de gebruiker bestanden wissen. Verzoeken in Overseerr en de
titels zelf blijven altijd staan; de app wist nooit iets zonder bevestiging.
"""
import json, os, re, signal, threading, time, unicodedata, uuid
import urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSIE = "1.10.1"  # gelijk houden met config.yaml
HIER = os.path.dirname(os.path.abspath(__file__))
CONFIG_MAP = os.environ.get("CONFIG_MAP", os.path.join(HIER, "config"))
OPTIES = os.environ.get("OPTIES", "/data/options.json")  # opties van de HA-app
POORT = int(os.environ.get("POORT", "8099"))
ALLEEN_IP = os.environ.get("ALLEEN_IP", "")  # in Home Assistant: alleen via de HA-login
STIL = 183 * 86400  # zo lang niets mee gebeurd: zes maanden niet bekeken
KLEIN = 5  # procent; minder telt als per ongeluk gestart
VERVERS = 1800
APPS = ("overseerr", "tautulli")
BEHEER = ("radarr", "sonarr")  # niet verplicht
PLEX_TV = os.environ.get("PLEX_TV", "https://plex.tv")
mensen = {}  # bekende kijkers en aanvragers, voor het scherm Wie is wie
plex_pin = {}  # lopende koppeling: nummer en apparaat-id
TITEL_BEWAARTIJD = 30 * 86400

slot = threading.Lock()
wekker = threading.Event()
wisslot = threading.Lock()
nalot = threading.Lock()
na_wissen = {}  # (soort, id) -> [wat, aantal keer gekeken]: Overseerr moet dit nog bijwerken
SNEL = int(os.environ.get("SNEL", "120"))  # na wissen vaker kijken of Plex de titel kwijt is
gezien = {}  # Sonarr-id -> afleveringen (seizoen, nummer) die niemand meer hoeft te zien
staat = {"items": [], "bijgewerkt": None, "fout": None, "let_op": None, "vrij": {}, "bezig": False}


class Fout(Exception):
    pass


# ---------- opslag ----------
def lees(naam, standaard):
    try:
        with open(os.path.join(CONFIG_MAP, naam), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return standaard


def bewaar(naam, data):
    os.makedirs(CONFIG_MAP, exist_ok=True)
    pad = os.path.join(CONFIG_MAP, naam)
    fd = os.open(pad + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(pad + ".tmp", pad)


# ---------- ophalen ----------
class GeenRedirect(urllib.request.HTTPRedirectHandler):
    """Volg geen doorverwijzing, zodat een sleutel nooit bij een ander adres belandt."""
    def redirect_request(self, *a, **k):
        return None


opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), GeenRedirect)


def haal(app, url, headers=None, methode="GET", body=None):
    # Foutmeldingen bevatten bewust nooit de url: bij Tautulli staat daar de sleutel in.
    try:
        data = None if body is None else json.dumps(body).encode()
        kop = {**(headers or {}), **({"Content-Type": "application/json"} if data else {})}
        with opener.open(urllib.request.Request(url, data, kop, method=methode), timeout=60) as r:
            ruw = r.read()
            if methode == "GET":
                return json.loads(ruw)
            try:
                return json.loads(ruw)
            except ValueError:
                return None
    except urllib.error.HTTPError as e:
        if e.code in (401, 403) or (app == "Tautulli" and e.code == 400):
            raise Fout(f"{app} weigert de API-sleutel. Controleer hem bij Instellingen.")
        if 300 <= e.code < 400:
            raise Fout(f"{app} stuurt door naar een ander adres. Gebruik het directe adres (IP en poort).")
        raise Fout(f"{app} gaf foutcode {e.code}.")
    except ValueError:
        raise Fout(f"{app} gaf een onverwacht antwoord. Klopt het adres?")
    except OSError:
        raise Fout(f"{app} is niet bereikbaar. Controleer het adres en of de app draait.")


def overseerr(cfg, pad):
    c = cfg["overseerr"]
    return haal("Overseerr", f"{c['url']}/api/v1{pad}", {"X-Api-Key": c["sleutel"]})


def arr(cfg, naam, pad, methode="GET", body=None):
    c = cfg[naam]
    return haal(naam.capitalize(), f"{c['url']}/api/v3{pad}", {"X-Api-Key": c["sleutel"]}, methode, body)


def plex_kop(client, sleutel=None):
    return {"Accept": "application/json", "X-Plex-Product": "Wie keek wat", "X-Plex-Client-Identifier": client,
            **({"X-Plex-Token": sleutel} if sleutel else {})}


def plex(cfg, pad, **par):
    c = cfg["plex"]
    q = "?" + urllib.parse.urlencode(par) if par else ""
    return haal("Plex", c["url"] + pad + q, plex_kop(c["client"], c["sleutel"])).get("MediaContainer") or {}


def plex_alles(cfg, pad, **par):
    rijen, stap = [], 1000
    while True:
        d = plex(cfg, pad, **par, **{"X-Plex-Container-Start": len(rijen), "X-Plex-Container-Size": stap})
        deel = d.get("Metadata") or []
        rijen += deel
        if len(deel) < stap or len(rijen) >= getal(d.get("totalSize") or 10**9):
            return rijen


def plex_gezien(cfg):
    """Wat Plex zelf als gezien kent. Dat dekt ook handmatig markeren en kijken van voor Tautulli."""
    namen = {a["id"]: a.get("name") or "" for a in plex(cfg, "/accounts").get("Account") or []}
    eigen, films = [], {}
    for lib in plex(cfg, "/library/sections").get("Directory") or []:
        pad = f"/library/sections/{lib['key']}/all"
        if lib.get("type") == "movie":
            films.update({str(m["ratingKey"]): getal(m.get("lastViewedAt"))
                          for m in plex_alles(cfg, pad, type=1) if getal(m.get("viewCount"))})
        elif lib.get("type") == "show":
            eigen += [(str(m.get("grandparentRatingKey")), getal(m.get("parentIndex")), getal(m.get("index")),
                       getal(m.get("lastViewedAt")))
                      for m in plex_alles(cfg, pad, type=4) if getal(m.get("viewCount"))]
    anderen = [h for h in plex_alles(cfg, "/status/sessions/history/all", sort="viewedAt:desc")
               if h.get("accountID") not in (0, 1, None) and h.get("type") in ("movie", "episode")]
    return {"eigenaar": namen.get(1) or "Eigenaar van Plex", "afleveringen": eigen, "films": films,
            "namen": namen, "anderen": anderen}


def verrijk_met_plex(items, p):
    op_rk = {(it["soort"], rk): it for it in items for rk in it["_rk"]}

    def kijker(it, naam):
        for k in it["kijkers"]:
            if naam.lower() in k["_namen"]:
                return k
        k = nieuwe_kijker(naam, None, {naam.lower()})
        it["kijkers"].append(k)
        return k

    for rk, s, e, op in p["afleveringen"]:
        it = op_rk.get(("serie", rk))
        if it:
            k = kijker(it, p["eigenaar"])
            if (s, e) not in k["_af"]:  # wat Tautulli al kent, heeft daar de juiste datum
                k["_af"].add((s, e))
                k["uit"] = max(k["uit"], op)
    for rk, op in p["films"].items():
        it = op_rk.get(("film", rk))
        if it:
            k = kijker(it, p["eigenaar"])
            k["af"], k["procent"], k["uit"] = True, 100, k["uit"] or op
    for h in p["anderen"]:
        naam = p["namen"].get(h["accountID"])
        film = h["type"] == "movie"
        rk = h.get("ratingKey") if film else (h.get("grandparentKey") or "").rsplit("/", 1)[-1]
        it = op_rk.get(("film" if film else "serie", str(rk)))
        if not naam or not it:
            continue
        k = kijker(it, naam)
        if film:
            k["af"], k["procent"] = True, 100
        else:
            k["_af"].add((getal(h.get("parentIndex")), getal(h.get("index"))))
        gezien_op = getal(h.get("viewedAt"))
        k["begin"], k["uit"] = vroegste(k["begin"], gezien_op), max(k["uit"], gezien_op)
        if not k["_tautulli"] and getal(h.get("viewedAt")) > k["op"]:
            k["op"] = getal(h.get("viewedAt"))
            k["aflevering"] = "" if film else f"S{getal(h.get('parentIndex'))} A{getal(h.get('index'))}"
            k["af"], k["procent"] = True, 100


def plex_start(wie):
    cfg = lees("instellingen.json", {})
    mag(cfg, wie)
    client = (cfg.get("plex") or {}).get("client") or str(uuid.uuid4())
    d = haal("Plex", PLEX_TV + "/api/v2/pins", plex_kop(client), "POST", {}) or {}
    if not d.get("code"):
        raise Fout("Plex gaf geen koppelcode. Probeer het later opnieuw.")
    plex_pin.clear()
    plex_pin.update(id=d["id"], client=client)
    return {"code": d["code"]}


def plex_klaar(vraag, wie):
    cfg = lees("instellingen.json", {})
    mag(cfg, wie)
    if not plex_pin:
        raise Fout("Begin opnieuw met koppelen.")
    url = nette_url("Plex", vraag.get("url"), "32400")
    d = haal("Plex", f"{PLEX_TV}/api/v2/pins/{plex_pin['id']}", plex_kop(plex_pin["client"]))
    if not d.get("authToken"):
        return {"klaar": False}
    nieuw = {**cfg, "eigenaar": cfg.get("eigenaar") or wie,
             "plex": {"url": url, "sleutel": d["authToken"], "client": plex_pin["client"]}}
    plex(nieuw, "/accounts")  # lukt alleen bij je eigen server
    bewaar("instellingen.json", nieuw)
    plex_pin.clear()
    return {"klaar": True}


def nette_url(naam, url, poort):
    url = str(url or "").strip().rstrip("/")
    d = urllib.parse.urlsplit(url)
    if d.scheme not in ("http", "https") or not d.hostname or d.query or d.username:
        raise Fout(f"Het adres van {naam} klopt niet. Voorbeeld: http://192.168.1.x:{poort}")
    return url


def tautulli(cfg, cmd, **par):
    c = cfg["tautulli"]
    q = urllib.parse.urlencode({"apikey": c["sleutel"], "cmd": cmd, **par})
    r = haal("Tautulli", f"{c['url']}/api/v2?{q}").get("response", {})
    if r.get("result") != "success":
        if "apikey" in str(r.get("message")).lower():
            raise Fout("Tautulli weigert de API-sleutel. Controleer hem bij Instellingen.")
        raise Fout("Tautulli kon de gegevens niet geven.")
    return r.get("data")


def tautulli_alles(cfg, cmd, **par):
    rijen, stap = [], 1000
    while True:
        d = tautulli(cfg, cmd, start=len(rijen), length=stap, **par) or {}
        deel = d.get("data") or []
        rijen += deel
        if not deel or len(rijen) >= int(d.get("recordsFiltered") or 0):
            return rijen


def alle_aanvragen(cfg):
    uit = []
    while True:
        d = overseerr(cfg, f"/request?take=100&skip={len(uit)}&filter=all&sort=added")
        uit += d["results"]
        if not d["results"] or len(uit) >= d["pageInfo"]["results"]:
            return uit


# ---------- samenvoegen ----------
def norm(t):
    t = unicodedata.normalize("NFKD", str(t or "")).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "", t.replace("&", "and")) or str(t or "").strip().lower()


def getal(x):
    try:
        return int(float(x))
    except (TypeError, ValueError):
        return 0


def tijd(iso):
    try:
        return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp())
    except (AttributeError, ValueError):
        return 0


def titels_ophalen(cfg, sleutels):
    """Overseerr geeft bij een aanvraag alleen een nummer; de titel vragen we los op."""
    cache = lees("titels.json", {})
    nu = time.time()
    mis = [s for s in sleutels if nu - cache.get(s, {}).get("op", 0) > TITEL_BEWAARTIJD]

    def een(s):
        soort, nr = s.split(":")
        try:
            d = overseerr(cfg, f"/{soort}/{nr}")
        except Fout:
            return s, None
        return s, {"titel": d.get("title") or d.get("name") or "",
                   "origineel": d.get("originalTitle") or d.get("originalName") or "",
                   "jaar": getal((d.get("releaseDate") or d.get("firstAirDate") or "")[:4]),
                   "poster": d.get("posterPath") or "", "op": nu}
    with ThreadPoolExecutor(6) as p:
        for s, d in p.map(een, mis):
            if d:
                cache[s] = d
    if mis:
        bewaar("titels.json", cache)
    return cache


def vroegste(a, b):
    return min(a, b) if a and b else a or b


def nieuwe_kijker(naam, nr, namen):
    return {"naam": naam, "op": 0, "procent": 0, "af": False, "nu": False, "aflevering": "",
            "_max": 0, "begin": 0, "uit": 0,  # eerste keer gestart, laatste keer iets uitgekeken
            "_af": set(), "_id": nr, "_namen": namen, "_tautulli": False}


def zonder_jaar(t):
    return re.sub(r"\s*\((19|20)\d\d\)$", "", str(t or ""))


def voeg_samen(bibliotheek, aanvragen, titels, historie):
    items, op_sleutel, op_titel = [], {}, {}

    def nieuw(soort, titel, jaar, **extra):
        it = {"soort": soort, "titel": titel, "jaar": jaar, "poster": "", "op_plex": False,
              "toegevoegd": 0, "grootte": 0, "status": "", "beheer": None, "stil": False, "_ids": set(), "_rk": set(), "aanvragers": [], "_plays": [], **extra}
        items.append(it)
        op_titel.setdefault((soort, norm(titel)), []).append(it)
        return it

    def zoek_titel(soort, namen, jaar):
        for n in namen:
            kand = op_titel.get((soort, norm(n)), []) if n else []
            for marge in (0, 1):
                for it in kand:
                    if jaar and it["jaar"] and abs(it["jaar"] - jaar) <= marge:
                        return it
            if len(kand) == 1 and not (jaar and kand[0]["jaar"]):
                return kand[0]
        return None

    for r in bibliotheek:
        soort = "film" if r["media_type"] == "movie" else "serie"
        it = nieuw(soort, r["title"], getal(r.get("year")), op_plex=True,
                   toegevoegd=getal(r.get("added_at")), grootte=getal(r.get("file_size")))
        op_sleutel[(soort, str(r["rating_key"]))] = it
        it["_rk"].add(str(r["rating_key"]))

    op_tmdb = {}
    for a in sorted(aanvragen, key=lambda a: a["id"]):
        if a.get("status") == 3:  # afgewezen
            continue
        m = a.get("media") or {}
        soort = "film" if a.get("type") == "movie" else "serie"
        s = f"{'movie' if soort == 'film' else 'tv'}:{m.get('tmdbId')}"
        t = titels.get(s) or {}
        it = op_tmdb.get(s)
        for veld in ("ratingKey", "ratingKey4k"):
            it = it or op_sleutel.get((soort, str(m.get(veld))))
        it = it or zoek_titel(soort, (t.get("titel"), t.get("origineel")), t.get("jaar"))
        it = it or nieuw(soort, t.get("titel") or f"Onbekende titel ({m.get('tmdbId')})", t.get("jaar") or 0)
        op_tmdb[s] = it
        it["_ids"].add(m.get("tmdbId") if soort == "film" else m.get("tvdbId"))
        it["poster"] = it["poster"] or t.get("poster", "")
        if t.get("origineel"):
            op_titel.setdefault((soort, norm(t["origineel"])), [])
            if it not in op_titel[(soort, norm(t["origineel"]))]:
                op_titel[(soort, norm(t["origineel"]))].append(it)
        ms = m.get("status4k") if a.get("is4k") else m.get("status")
        if not it["op_plex"]:
            it["status"] = ("wacht" if a.get("status") == 1 else
                            "bezig" if ms in (1, 2, 3) else "weg")
        u = a.get("requestedBy") or {}
        it["aanvragers"].append({
            "naam": u.get("displayName") or u.get("plexUsername") or "Onbekend",
            "op": tijd(a.get("createdAt")),
            "seizoenen": sorted(x["seasonNumber"] for x in a.get("seasons") or []),
            "_id": u.get("plexId"), "_wie": str(u.get("id")),
            "_namen": {str(n).lower() for n in (u.get("displayName"), u.get("plexUsername")) if n}})

    for h in historie:
        soort = {"movie": "film", "episode": "serie"}.get(h.get("media_type"))
        if not soort:
            continue
        titel = h.get("title") if soort == "film" else h.get("grandparent_title")
        rk = h.get("rating_key") if soort == "film" else h.get("grandparent_rating_key")
        jaar = getal(h.get("year")) if soort == "film" else 0
        it = op_sleutel.get((soort, str(rk)))
        if not it:  # Plex gaf de titel een nieuw nummer, of hij is verwijderd
            kand = op_titel.get((soort, norm(titel)), [])
            if not kand and soort == "serie":  # 'Paradise' en 'Paradise (2025)' zijn dezelfde
                kand = [x for x in items if x["soort"] == "serie"
                        and norm(zonder_jaar(x["titel"])) == norm(zonder_jaar(titel))]
                j = re.search(r"\(((?:19|20)\d\d)\)$", str(titel or ""))
                if j:
                    kand = [x for x in kand if not x["jaar"] or abs(x["jaar"] - int(j[1])) <= 1]
            it = zoek_titel(soort, (titel,), jaar) if soort == "film" else (kand[0] if len(kand) == 1 else None)
        if not it:
            it = nieuw(soort, titel or "Onbekende titel", jaar, status="weg")
            op_sleutel[(soort, str(rk))] = it
        it["_plays"].append(h)

    for nr, it in enumerate(items):
        it["id"] = nr
        kijkers = {}
        for h in it.pop("_plays"):
            naam = h.get("friendly_name") or h.get("user") or "Onbekend"
            k = kijkers.setdefault(str(h.get("user_id") or naam), nieuwe_kijker(
                naam, h.get("user_id"), {naam.lower(), str(h.get("user")).lower()}))
            k["_tautulli"] = True
            af = getal(h.get("watched_status")) == 1
            pct = min(getal(h.get("percent_complete")), 100)
            nu = h.get("state") in ("playing", "paused", "buffering")
            op = getal(h.get("stopped")) or getal(h.get("date"))
            nummer = (getal(h.get("parent_media_index")), getal(h.get("media_index")))
            code = "S%d A%d" % nummer if it["soort"] == "serie" else ""
            if af and code:
                k["_af"].add(nummer)
            k["_max"] = max(k["_max"], pct)
            k["begin"] = vroegste(k["begin"], getal(h.get("started")) or getal(h.get("date")))
            if af:
                k["uit"] = max(k["uit"], op)
            if it["soort"] == "film":
                k["af"] = k["af"] or af
                k["procent"] = max(k["procent"], pct)
            if op >= k["op"]:
                k["op"], k["aflevering"] = op, code
                if code:
                    k["af"], k["procent"] = af, pct
            k["nu"] = k["nu"] or nu
        it["kijkers"] = list(kijkers.values())
    return items


def voeg_kijkers_samen(a, b):
    """Twee accounts van dezelfde persoon worden een kijker."""
    nieuwst, ander = (a, b) if (a["nu"], a["op"]) >= (b["nu"], b["op"]) else (b, a)
    uit = {**nieuwst, "_af": a["_af"] | b["_af"], "nu": a["nu"] or b["nu"], "_max": max(a["_max"], b["_max"]),
           "begin": vroegste(a["begin"], b["begin"]), "uit": max(a["uit"], b["uit"])}
    if not nieuwst["aflevering"] and not ander["aflevering"]:  # film
        uit["af"], uit["procent"] = a["af"] or b["af"], max(a["procent"], b["procent"])
    return uit


def rond_af(items, personen):
    """Bepaal wie wie is, geef iedereen een naam en maak de lijst per titel af."""
    alle_k = [k for it in items for k in it["kijkers"]]
    alle_a = [a for it in items for a in it["aanvragers"]]
    nummer_bij = {norm(n): str(k["_id"]) for k in alle_k if k["_id"] for n in k["_namen"]}
    kijkers, aanvragers, herken = {}, {}, {}
    for k in alle_k:
        eigen = norm(k["naam"])
        k["_wie"] = str(k["_id"]) if k["_id"] else nummer_bij.get(eigen, "naam:" + eigen)
        if k["_id"] or k["_wie"] not in kijkers:
            kijkers[k["_wie"]] = k["naam"]
    for a in alle_a:
        aanvragers.setdefault(a["_wie"], a["naam"])
        for n in a["_namen"]:
            herken.setdefault(norm(n), a["_wie"])
        if a["_id"]:
            herken["nr" + str(a["_id"])] = a["_wie"]
    gekozen, namen = personen.get("kijkers") or {}, personen.get("namen") or {}
    vanzelf = {}
    for k in alle_k:
        gok = herken.get("nr" + str(k["_id"])) or next(
            (herken[norm(n)] for n in sorted(k["_namen"]) if norm(n) in herken), "")
        if gok:
            vanzelf[k["_wie"]] = gok

    def persoon(kijker):
        keus = gekozen.get(kijker)
        if keus == "geen":
            return ""
        return keus if keus in aanvragers else vanzelf.get(kijker, "")

    for it in items:
        samen = {}
        for k in it["kijkers"]:
            wie = persoon(k["_wie"])
            k["naam"] = (namen.get(wie) or aanvragers[wie]) if wie else kijkers[k["_wie"]]
            sleutel = "p" + wie if wie else k["_wie"]
            samen[sleutel] = voeg_kijkers_samen(samen[sleutel], k) if sleutel in samen else k
        for k in samen.values():  # per ongeluk gestart: nooit verder dan een paar procent
            k["klein"] = not (k["nu"] or k["af"] or k["_af"]) and k["_max"] < KLEIN
        lijst = sorted(samen.values(), key=lambda k: (not k["klein"], k["nu"], k["op"]), reverse=True)
        for a in it["aanvragers"]:
            k = samen.get("p" + a["_wie"])
            a["gekeken"] = k is not None and not k["klein"]
            a["kijker"] = next((n for n, x in enumerate(lijst) if x is k), None)
            a["naam"] = namen.get(a["_wie"]) or a["naam"]
        for x in it["aanvragers"] + lijst:
            for veld in ("_id", "_namen", "_wie", "_tautulli", "_max"):
                x.pop(veld, None)
        for k in lijst:
            k["afleveringen"] = len(k["_af"])
        it["kijkers"] = lijst
    return {"kijkers": [{"id": i, "naam": n, "vanzelf": vanzelf.get(i, "")} for i, n in kijkers.items()],
            "aanvragers": [{"id": i, "naam": n} for i, n in aanvragers.items()]}


def bewaar_personen(vraag, wie):
    mag(lees("instellingen.json", {}), wie)
    schoon = {}
    for deel in ("kijkers", "namen"):
        d = vraag.get(deel)
        if not isinstance(d, dict) or len(d) > 500:
            raise Fout("Ongeldige invoer")
        schoon[deel] = {str(k)[:200]: str(v).strip()[:60] for k, v in d.items() if str(v).strip()}
    bewaar("personen.json", schoon)


def zoek_beheer(it, lijst, id_veld):
    """Alleen een zekere match telt, want hier hangt verwijderen aan vast."""
    ids = {i for i in it["_ids"] if i}
    if len(ids) > 1:
        return None
    if ids:
        kand = [x for x in lijst if x.get(id_veld) in ids]
    else:
        kand = [x for x in lijst if it["jaar"] and x.get("year") == it["jaar"]
                and norm(it["titel"]) in (norm(x.get("title")), norm(x.get("originalTitle")))]
    return kand[0] if len(kand) == 1 else None


def bestand_afleveringen(afleveringen):
    per = {}
    for e in afleveringen:
        if e.get("hasFile") and e.get("episodeFileId"):
            per.setdefault(e["episodeFileId"], []).append(e)
    return per


def nummer_van(e):
    return e["seasonNumber"], e["episodeNumber"]


def kies(per_bestand, wat, bekeken, seizoen=None):
    """Bestanden om te wissen. Elke aflevering in een bestand moet aan de keuze voldoen."""
    def hoort(e):
        return (wat == "alles" or (wat == "gezien" and nummer_van(e) in bekeken)
                or (wat == "seizoen" and e["seasonNumber"] == seizoen))
    return {f: es for f, es in per_bestand.items() if all(map(hoort, es))}


def niemand_meer(it, schijf):
    """Afleveringen die bekeken zijn, en ook door de aanvrager en iedereen die nog bezig is."""
    echt = [k for k in it["kijkers"] if not k["klein"]]
    bezig = [k["_af"] for k in echt if k["begin"] and schijf - k["_af"]]

    def mag_weg(n):
        for a in it["aanvragers"]:
            if a["seizoenen"] and n[0] not in a["seizoenen"]:
                continue
            if a["kijker"] is None or n not in it["kijkers"][a["kijker"]]["_af"]:
                return False
        return any(n in k["_af"] for k in echt) and all(n in af for af in bezig)
    return {n for n in schijf if mag_weg(n)}


def is_stil(it, nieuwste=0):
    """Zes maanden niet bekeken, niet aangevraagd en niets nieuws bijgekomen."""
    if not it["toegevoegd"] or not it["beheer"]["bestanden"]:
        return False
    momenten = [it["toegevoegd"], nieuwste] + [a["op"] for a in it["aanvragers"]]
    for k in it["kijkers"]:
        if k["nu"]:
            return False
        if not k["klein"]:
            momenten += [k["op"], k["uit"]]
    return max(momenten) < time.time() - STIL


def maandmelding(items):
    """Stuur eens per maand twee getallen naar een automatisering in Home Assistant, geen titels of namen."""
    try:
        with open(OPTIES, encoding="utf-8") as f:
            url = json.load(f).get("melding_url")
    except (OSError, ValueError):
        return
    nu = time.gmtime()
    maand = time.strftime("%Y-%m", nu)
    if not url or nu.tm_hour < 9 or lees("melding.json", {}).get("maand") == maand:
        return
    stil = {(it["soort"], it["beheer"]["id"]): it["beheer"]["grootte"] for it in items if it["stil"]}
    if stil:
        haal("Home Assistant", url, None, "POST", {
            "aantal": len(stil), "films": sum(s == "film" for s, _ in stil),
            "series": sum(s == "serie" for s, _ in stil), "gb": round(sum(stil.values()) / 1e9)})
        print(f"Maandelijkse melding gestuurd: {len(stil)} titels.", flush=True)
    bewaar("melding.json", {"maand": maand})


def vrije_ruimte(cfg):
    """Vrije ruimte per soort, gemeten op de mappen waar Radarr en Sonarr in opslaan."""
    uit = {}
    for app, soort in (("radarr", "films"), ("sonarr", "series")):
        try:
            if ingevuld(cfg, app):
                vrij = {getal(m.get("freeSpace")) for m in arr(cfg, app, "/rootfolder")} - {0}
                if vrij:
                    uit[soort] = max(vrij)
        except Fout:
            pass
    return uit


def bewaar_na_wissen():
    with nalot:
        bewaar("na_wissen.json", [[s, n, *v] for (s, n), v in list(na_wissen.items())])


def is_afgelopen(s, afleveringen):
    """Afgelopen volgens Sonarr, en er staat ook geen aflevering meer gepland."""
    return s.get("status") == "ended" and not s.get("nextAiring") and not any(
        tijd(e.get("airDateUtc")) > time.time() for e in afleveringen)


def koppel_beheer(cfg, items):
    films = arr(cfg, "radarr", "/movie") if ingevuld(cfg, "radarr") else []
    series = arr(cfg, "sonarr", "/series") if ingevuld(cfg, "sonarr") else []
    paren = []
    for it in items:
        if it["soort"] == "film":
            m = zoek_beheer(it, films, "tmdbId")
            if m:
                it["beheer"] = {"id": m["id"], "titel": m["title"], "pad": m.get("path", ""),
                                "bestanden": int(bool(m.get("hasFile"))), "grootte": getal(m.get("sizeOnDisk"))}
                it["stil"] = is_stil(it)
        else:
            s = zoek_beheer(it, series, "tvdbId")
            if s:
                paren.append((it, s))
    met = {s["id"] for _, s in paren}
    with ThreadPoolExecutor(6) as p:
        afl = dict(zip(met, p.map(lambda i: arr(cfg, "sonarr", f"/episode?seriesId={i}"), met)))
    nieuw_gezien, nu = {}, time.time()
    for it, s in paren:
        weg = niemand_meer(it, {nummer_van(e) for e in afl[s["id"]] if e.get("hasFile")})
        nieuw_gezien[s["id"]] = nieuw_gezien.get(s["id"], weg) & weg
    for it, s in paren:
        es = afl[s["id"]]
        per = bestand_afleveringen(es)
        schijf = {nummer_van(e) for x in per.values() for e in x if e["seasonNumber"] > 0}
        for k in it["kijkers"]:
            k["gezien"] = len(schijf & k["_af"])
            k["mist"] = ["S%d A%d" % n for n in sorted(schijf - k["_af"])[:8]]
        seizoenen = [x for x in s.get("seasons") or [] if x["seasonNumber"] > 0]
        laatste = max(seizoenen, key=lambda x: x["seasonNumber"], default={})
        maat = {x["seasonNumber"]: getal((x.get("statistics") or {}).get("sizeOnDisk")) for x in s.get("seasons") or []}
        per_seizoen = []
        for nr in sorted({e["seasonNumber"] for x in per.values() for e in x}):
            hier = {nummer_van(e) for x in per.values() for e in x if e["seasonNumber"] == nr}
            per_seizoen.append({"nr": nr, "bestanden": sum(map(len, kies(per, "seizoen", (), nr).values())),
                                "afleveringen": len(hier), "grootte": maat.get(nr, 0),
                                "klaar": [n for n, k in enumerate(it["kijkers"]) if hier <= k["_af"]]})
        it["beheer"] = {
            "id": s["id"], "titel": s["title"], "pad": s.get("path", ""),
            "seizoenen": per_seizoen,
            "bestanden": sum(map(len, per.values())), "op_schijf": len(schijf),
            "bekeken": sum(map(len, kies(per, "gezien", nieuw_gezien[s["id"]]).values())),
            "grootte": getal((s.get("statistics") or {}).get("sizeOnDisk")),
            "mist": sum(1 for e in es if e["seasonNumber"] > 0 and e.get("monitored") and not e.get("hasFile")
                        and 0 < tijd(e.get("airDateUtc")) < nu),
            "volgt": bool(s.get("monitored") and laatste.get("monitored")),
            "nieuwe_seizoenen": bool(s.get("monitored") and s.get("monitorNewItems", "all") == "all"),
            "afgelopen": is_afgelopen(s, es), "volgende": tijd(s.get("nextAiring"))}
        it["stil"] = is_stil(it, max((tijd(e.get("airDateUtc")) for x in per.values() for e in x), default=0))
    return nieuw_gezien


def overal_weg(cfg, s):
    """Haal een afgelopen serie met bestanden uit Sonarr, en met alle verzoeken uit Overseerr."""
    if not s.get("tvdbId"):
        raise Fout("Deze serie heeft geen herkenbaar nummer. Er is niets gewist.")
    # Eerst opzoeken: lukt dat niet, dan is er nog niets gewist.
    media = {a["media"]["id"] for a in alle_aanvragen(cfg)
             if a.get("type") == "tv" and (a.get("media") or {}).get("tvdbId") == s["tvdbId"]}
    arr(cfg, "sonarr", f"/series/{s['id']}?deleteFiles=true&addImportListExclusion=false", "DELETE")
    c = cfg["overseerr"]
    try:
        for m in media:
            haal("Overseerr", f"{c['url']}/api/v1/media/{m}", {"X-Api-Key": c["sleutel"]}, "DELETE")
    except Fout as e:
        raise Fout(f"De serie is uit Sonarr en van de schijf verwijderd, maar niet uit Overseerr. {e}")


def volg_nieuwe(vraag, wie):
    """Laat Sonarr alleen nieuwe afleveringen ophalen, niets wat al is uitgezonden."""
    cfg = lees("instellingen.json", {})
    nr = vraag.get("id")
    if type(nr) is not int or not ingevuld(cfg, "sonarr"):
        raise Fout("Ongeldige invoer")
    with wisslot:
        s = arr(cfg, "sonarr", f"/series/{nr}")
        if s.get("title") != vraag.get("titel"):
            raise Fout("De serie is intussen veranderd. Ververs en probeer het opnieuw.")
        es = arr(cfg, "sonarr", f"/episode?seriesId={nr}")
        seizoenen = [x for x in s.get("seasons") or [] if x["seasonNumber"] > 0]
        if not seizoenen:
            raise Fout("Sonarr kent nog geen seizoenen van deze serie.")
        # Al uitgezonden en niet gevolgd (of de hele serie stond uit): dat moet zo blijven.
        oud = [e for e in es if not e.get("hasFile") and 0 < tijd(e.get("airDateUtc")) <= time.time()
               and not (e.get("monitored") and s.get("monitored"))]
        ids = [e["id"] for e in oud]
        if any(e.get("monitored") for e in oud):
            arr(cfg, "sonarr", "/episode/monitor", "PUT", {"episodeIds": ids, "monitored": False})
        max(seizoenen, key=lambda x: x["seasonNumber"])["monitored"] = True
        s["monitored"], s["monitorNewItems"] = True, "all"
        arr(cfg, "sonarr", f"/series/{nr}", "PUT", s)
        if ids:  # een seizoen aanzetten zet in Sonarr ook alle oude afleveringen aan
            arr(cfg, "sonarr", "/episode/monitor", "PUT", {"episodeIds": ids, "monitored": False})
    print(f"Nieuwe afleveringen volgen aangezet door {wie or 'onbekend'}: {s['title']}", flush=True)


def verwijder(vraag, wie):
    """Wist bestanden. Eerst niet meer volgen, anders worden ze meteen opnieuw gedownload."""
    cfg = lees("instellingen.json", {})
    soort, nr, wat = vraag.get("soort"), vraag.get("id"), vraag.get("wat")
    if soort not in ("film", "serie") or type(nr) is not int or wat not in ("alles", "gezien", "overal", "seizoen"):
        raise Fout("Ongeldige invoer")
    seizoen = vraag.get("seizoen")
    if (soort == "film" and wat != "alles") or (wat == "seizoen" and type(seizoen) is not int):
        raise Fout("Ongeldige invoer")
    app = "radarr" if soort == "film" else "sonarr"
    if not ingevuld(cfg, app):
        raise Fout(f"{app.capitalize()} is niet gekoppeld.")
    veranderd = Fout("De bestanden zijn intussen veranderd. Er is niets gewist. Ververs en probeer het opnieuw.")
    with wisslot:
        if soort == "film":
            m = arr(cfg, "radarr", f"/movie/{nr}")
            if not m.get("hasFile") or not m.get("movieFileId") or m.get("title") != vraag.get("titel"):
                raise veranderd
            stap1 = ("/movie/editor", "PUT", {"movieIds": [nr], "monitored": False})
            stap2 = (f"/moviefile/{m['movieFileId']}", "DELETE", None)
            aantal = 1
        else:
            s = arr(cfg, "sonarr", f"/series/{nr}")
            with slot:
                bekeken = set(gezien.get(nr, ()))
            es = arr(cfg, "sonarr", f"/episode?seriesId={nr}")
            if wat == "overal":
                aantal = sum(map(len, bestand_afleveringen(es).values()))
                if aantal != vraag.get("aantal") or s.get("title") != vraag.get("titel") or not (is_afgelopen(s, es) or vraag.get("loopt_nog") is True):
                    raise veranderd
                overal_weg(cfg, s)
                na_wissen[(soort, nr)] = [wat, 0]
                bewaar_na_wissen()
                print(f"Overal verwijderd door {wie or 'onbekend'}: {s['title']} ({aantal} afleveringen)", flush=True)
                return
            doel = kies(bestand_afleveringen(es), wat, bekeken, seizoen)
            aantal = sum(map(len, doel.values()))
            if not doel or aantal != vraag.get("aantal") or s.get("title") != vraag.get("titel"):
                raise veranderd
            stap1 = ("/episode/monitor", "PUT", {"episodeIds": [e["id"] for es in doel.values() for e in es],
                                                 "monitored": False})
            stap2 = ("/episodefile/bulk", "DELETE", {"episodeFileIds": list(doel)})
        arr(cfg, app, *stap1)
        try:
            arr(cfg, app, *stap2)
        except Fout as e:
            raise Fout(f"Het wissen is niet (helemaal) gelukt; controleer {app.capitalize()}. {e}")
    na_wissen[(soort, nr)] = [wat, 0]
    bewaar_na_wissen()
    soortwis = f"seizoen {seizoen}" if wat == "seizoen" else wat
    print(f"Gewist door {wie or 'onbekend'}: {vraag['titel']} ({soort}, {soortwis}, {aantal})", flush=True)


def werk_overseerr_bij(cfg, items):
    """Overseerr kijkt zelf maar eens per dag of iets nog bestaat. Start die controle nu.

    Dat heeft pas zin als Plex de titel kwijt is; tot die tijd blijft hij 'beschikbaar'.
    Verzoeken blijven bij deze controle staan.
    """
    op_plex = {(it["soort"], it["beheer"]["id"]) for it in items if it["op_plex"] and it["beheer"]}
    klaar = []
    for sleutel, stand in list(na_wissen.items()):
        stand[1] += 1
        if (stand[1] >= 3) if stand[0] != "alles" else (sleutel not in op_plex):
            klaar.append(sleutel)
        elif stand[1] > 15:
            na_wissen.pop(sleutel, None)
            print("Plex toont een gewiste titel nog steeds; Overseerr werkt later zelf bij.", flush=True)
    if not klaar:
        return
    taken = overseerr(cfg, "/settings/jobs")
    if any(t.get("id") == "availability-sync" and t.get("running") for t in taken):
        return  # volgende ronde opnieuw
    c = cfg["overseerr"]
    haal("Overseerr", f"{c['url']}/api/v1/settings/jobs/availability-sync/run",
         {"X-Api-Key": c["sleutel"]}, "POST", {})
    for sleutel in klaar:
        na_wissen.pop(sleutel, None)
    print("Overseerr gevraagd de beschikbaarheid bij te werken.", flush=True)


def volg_opnieuw_aangevraagd(cfg):
    """Een nieuw verzoek in Overseerr moet gewiste afleveringen weer laten downloaden.

    Overseerr zet alleen het seizoen op volgen. Stond dat al aan, dan blijven losse afleveringen
    die na het wissen niet meer gevolgd worden overgeslagen. Elk verzoek wordt een keer verwerkt.
    """
    aanvragen = overseerr(cfg, "/request?take=50&skip=0&filter=all&sort=added")["results"]
    stand = lees("aanvragen.json", None)
    if stand is None:  # eerste keer: oude verzoeken met rust laten
        bewaar("aanvragen.json", {"vanaf": max((a["id"] for a in aanvragen), default=0), "klaar": []})
        return
    nieuw = [a for a in aanvragen if a["id"] > stand["vanaf"] and a["id"] not in stand["klaar"]
             and a.get("type") == "tv" and a.get("status") in (2, 5)]
    if not nieuw:
        return
    series = arr(cfg, "sonarr", "/series")
    nu = time.time()
    for a in nieuw:
        tvdb = (a.get("media") or {}).get("tvdbId")
        s = next((x for x in series if tvdb and x.get("tvdbId") == tvdb), None)
        es = arr(cfg, "sonarr", f"/episode?seriesId={s['id']}") if s else []
        if not es:  # Overseerr of Sonarr is nog bezig; na een dag niet meer proberen
            if nu - tijd(a.get("createdAt")) > 86400:
                stand["klaar"].append(a["id"])
            continue
        seizoenen = {x["seasonNumber"] for x in a.get("seasons") or []}
        doel = [e for e in es if e["seasonNumber"] in seizoenen and not e.get("hasFile") and not e.get("monitored")]
        if doel:
            arr(cfg, "sonarr", "/episode/monitor", "PUT", {"episodeIds": [e["id"] for e in doel], "monitored": True})
            for nr in sorted({e["seasonNumber"] for e in doel if 0 < tijd(e.get("airDateUtc")) < nu}):
                arr(cfg, "sonarr", "/command", "POST", {"name": "SeasonSearch", "seriesId": s["id"], "seasonNumber": nr})
            print(f"Opnieuw aangevraagd: {s['title']}, {len(doel)} afleveringen worden weer gevolgd en gezocht.", flush=True)
        stand["klaar"].append(a["id"])
    bewaar("aanvragen.json", stand)


def aanvraaglus():
    while True:
        try:
            cfg = lees("instellingen.json", {})
            if compleet(cfg) and ingevuld(cfg, "sonarr"):
                with wisslot:
                    volg_opnieuw_aangevraagd(cfg)
        except Fout as e:
            print("Nieuwe aanvragen controleren lukte niet:", e, flush=True)
        except Exception as e:
            print("Onverwachte fout bij aanvragen:", type(e).__name__, e, flush=True)
        time.sleep(SNEL)


def ingevuld(cfg, a):
    return bool(cfg.get(a, {}).get("url") and cfg.get(a, {}).get("sleutel"))


def compleet(cfg):
    return all(ingevuld(cfg, a) for a in APPS)


def ververs():
    cfg = lees("instellingen.json", {})
    if not compleet(cfg):
        return
    staat["bezig"] = True
    try:
        bieb = []
        for lib in tautulli(cfg, "get_libraries") or []:
            if lib.get("section_type") in ("movie", "show"):
                # Zonder verversen geeft Tautulli een oude, bewaarde lijst terug.
                tautulli(cfg, "get_library_media_info", section_id=lib["section_id"], length=1, refresh="true")
                deel = tautulli_alles(cfg, "get_library_media_info", section_id=lib["section_id"])
                if not deel and getal(lib.get("count")):
                    raise Fout("Tautulli kreeg geen titels van Plex. Draait Plex?")
                bieb += deel
        historie = tautulli_alles(cfg, "get_history", grouping=0, include_activity=1,
                                  order_column="date", order_dir="desc")
        aanvragen = alle_aanvragen(cfg)
        nodig = {f"{'movie' if a.get('type') == 'movie' else 'tv'}:{a['media']['tmdbId']}"
                 for a in aanvragen if a.get("media")}
        items = voeg_samen(bieb, aanvragen, titels_ophalen(cfg, nodig), historie)
        let_op, nieuw_gezien = None, {}
        if ingevuld(cfg, "plex"):
            try:
                verrijk_met_plex(items, plex_gezien(cfg))
            except Fout as e:
                let_op = f"{e} Wat je in Plex zelf als gezien markeerde, telt nu niet mee."
        bekend = rond_af(items, lees("personen.json", {}))
        beheer_fout = False
        try:
            nieuw_gezien = koppel_beheer(cfg, items)
        except Fout as e:  # de lijst zelf blijft bruikbaar
            let_op, beheer_fout = f"{e} Verwijderen kan nu niet.", True
            for it in items:
                it["beheer"], it["stil"] = None, False
        for it in items:
            it.pop("_ids"), it.pop("_rk")
            for k in it["kijkers"]:
                k.pop("_af")
        vrij = vrije_ruimte(cfg)
        with slot:
            mensen.clear()
            mensen.update(bekend)
            gezien.clear()
            gezien.update(nieuw_gezien)
            staat.update(items=items, bijgewerkt=int(time.time()), fout=None, let_op=let_op, vrij=vrij)
        if not beheer_fout:
            try:
                maandmelding(items)
            except Fout as e:
                print("Melding sturen lukte niet:", e, flush=True)
        if na_wissen and not beheer_fout:
            try:
                werk_overseerr_bij(cfg, items)
            finally:
                bewaar_na_wissen()
    except Fout as e:
        staat["fout"] = str(e)
    except Exception as e:  # de lus moet blijven draaien
        print("Onverwachte fout:", type(e).__name__, e, flush=True)
        staat["fout"] = "Er ging iets mis bij het verwerken. Kijk in het logboek van de container."
    finally:
        staat["bezig"] = False


def lus():
    while True:
        wekker.clear()
        ververs()
        wekker.wait(SNEL if na_wissen else VERVERS)


# ---------- webserver ----------
def mag(cfg, wie):
    """Wie de app koppelt, is de eigenaar. HA geeft de ingelogde gebruiker zelf door."""
    if cfg.get("eigenaar") and cfg["eigenaar"] != wie:
        raise Fout("Alleen degene die de app heeft gekoppeld, mag dit doen.")


def stel_in(nieuw, wie):
    cfg = lees("instellingen.json", {})
    mag(cfg, wie)
    uit = {"eigenaar": cfg.get("eigenaar") or wie, **({"plex": cfg["plex"]} if cfg.get("plex") else {})}
    for a in APPS + BEHEER:
        n, oud = nieuw.get(a) or {}, cfg.get(a, {})
        url = str(n.get("url") or "").strip().rstrip("/")
        sleutel = str(n.get("sleutel") or "").strip()
        if a in BEHEER and not url:
            continue
        url = nette_url(a.capitalize(), url, {"overseerr": 5055, "tautulli": 8181, "radarr": 7878}.get(a, 8989))
        if not sleutel:
            if not oud.get("sleutel") or oud.get("url") != url:
                raise Fout(f"Vul de API-sleutel van {a.capitalize()} in.")
            sleutel = oud["sleutel"]
        uit[a] = {"url": url, "sleutel": sleutel}
    overseerr(uit, "/request?take=1")
    tautulli(uit, "get_libraries")
    for a in BEHEER:
        if a in uit and (arr(uit, a, "/system/status") or {}).get("appName") != a.capitalize():
            raise Fout(f"Op het adres van {a.capitalize()} draait een andere app.")
    bewaar("instellingen.json", uit)


class Web(BaseHTTPRequestHandler):
    def stuur(self, code, inhoud, soort="application/json"):
        data = inhoud if isinstance(inhoud, bytes) else json.dumps(inhoud, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", soort + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(data)

    def parse_request(self):
        if not super().parse_request():
            return False
        if ALLEEN_IP and self.client_address[0] != ALLEEN_IP:
            self.send_error(403)
            return False
        return True

    def do_GET(self):
        pad = self.path.split("?")[0]
        if pad == "/":
            with open(os.path.join(HIER, "index.html"), "rb") as f:
                self.stuur(200, f.read(), "text/html")
        elif pad == "/api/data":
            cfg = lees("instellingen.json", {})
            with slot:
                self.stuur(200, {**staat, "ingesteld": compleet(cfg), "versie": VERSIE})
        elif pad == "/api/personen":
            with slot:
                self.stuur(200, {**mensen, "gekozen": lees("personen.json", {})})
        elif pad == "/api/instellingen":  # geeft nooit een sleutel terug
            cfg = lees("instellingen.json", {})
            self.stuur(200, {a: {"url": cfg.get(a, {}).get("url", ""),
                                 "heeft_sleutel": bool(cfg.get(a, {}).get("sleutel"))} for a in APPS + BEHEER + ("plex",)})
        else:
            self.stuur(404, {"fout": "Niet gevonden"})

    def do_POST(self):
        # De eigen header voorkomt dat een andere website dit vanuit je browser aanroept.
        if self.headers.get("X-Wiekeek") != "1":
            return self.stuur(403, {"fout": "Geweigerd"})
        n = getal(self.headers.get("Content-Length"))
        if not 0 <= n <= 60000:
            return self.stuur(413, {"fout": "Te groot"})
        body = self.rfile.read(n)
        wie = self.headers.get("X-Remote-User-Id") or ""
        try:
            if self.path == "/api/instellingen":
                stel_in(json.loads(body), wie)
            elif self.path == "/api/plex/start":
                return self.stuur(200, plex_start(wie))
            elif self.path == "/api/plex/klaar":
                uit = plex_klaar(json.loads(body), wie)
                if uit["klaar"]:
                    staat["bezig"] = True
                    wekker.set()
                return self.stuur(200, uit)
            elif self.path == "/api/personen":
                bewaar_personen(json.loads(body), wie)
            elif self.path == "/api/volgen":
                mag(lees("instellingen.json", {}), wie)
                volg_nieuwe(json.loads(body), self.headers.get("X-Remote-User-Name"))
            elif self.path == "/api/verwijderen":
                mag(lees("instellingen.json", {}), wie)
                vraag = json.loads(body)
                verwijder(vraag, self.headers.get("X-Remote-User-Name"))
                if vraag.get("reeks"):  # er volgen er meer; daarna ververst de pagina in een keer
                    return self.stuur(200, {"ok": True})
            elif self.path != "/api/ververs":
                return self.stuur(404, {"fout": "Niet gevonden"})
            staat["bezig"] = True
            wekker.set()
            self.stuur(200, {"ok": True})
        except Fout as e:
            self.stuur(400, {"fout": str(e)})
        except (ValueError, AttributeError):
            self.stuur(400, {"fout": "Ongeldige invoer"})
        except OSError:
            self.stuur(500, {"fout": "Opslaan lukt niet: geen schrijfrechten op de map config."})

    def log_message(self, *a):
        pass


def stop_netjes(*_):
    """Home Assistant vraagt om te stoppen: maak een lopende wisopdracht eerst af."""
    wisslot.acquire(timeout=8)
    print("Wie keek wat is gestopt.", flush=True)
    os._exit(0)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, stop_netjes)
    na_wissen.update({(s, n): [w, k] for s, n, w, k in lees("na_wissen.json", [])})
    threading.Thread(target=lus, daemon=True).start()
    threading.Thread(target=aanvraaglus, daemon=True).start()
    print(f"Wie keek wat draait op poort {POORT}", flush=True)
    ThreadingHTTPServer(("", POORT), Web).serve_forever()

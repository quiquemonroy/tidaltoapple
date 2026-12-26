import json
import os
import re
import smtplib
import sys
import time
from datetime import datetime
from email.message import EmailMessage
import requests
import tidalapi
from dotenv import load_dotenv

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))
#df
AM_USER_TOKEN = os.getenv("AM_USER_TOKEN")
STOREFRONT = os.getenv("STOREFRONT", "es")
SMTP_EMAIL = os.getenv("SMTP_EMAIL")
SMTP_APP_PASSWORD = os.getenv("SMTP_APP_PASSWORD")
ALERT_TO_EMAIL = os.getenv("ALERT_TO_EMAIL", SMTP_EMAIL)

TIDAL_SESSION_FILE = os.path.join(BASE_DIR, "tidal_session.json")
CACHE_FILE = os.path.join(BASE_DIR, "match_cache.json")

if not AM_USER_TOKEN:
    raise ValueError("Falta AM_USER_TOKEN en el archivo .env")


def fetch_am_bearer_token():
    headers = {"User-Agent": "Mozilla/5.0"}
    try:
        r = requests.get("https://music.apple.com", headers=headers, timeout=15)
        r.raise_for_status()
        match_js = re.search(r'/(assets/index[^"\']+\.js)', r.text)
        if not match_js:
            return None
        js_url = f"https://music.apple.com/{match_js.group(1)}"
        r_js = requests.get(js_url, headers=headers, timeout=20)
        r_js.raise_for_status()
        match_token = re.search(r'(eyJh[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)', r_js.text)
        return match_token.group(1) if match_token else None
    except Exception as e:
        print(f"Aviso: no se pudo extraer AM_BEARER_TOKEN automáticamente ({e}).", flush=True)
        return None


AM_BEARER_TOKEN = fetch_am_bearer_token() or os.getenv("AM_BEARER_TOKEN")
if not AM_BEARER_TOKEN:
    raise ValueError("No se pudo obtener AM_BEARER_TOKEN ni automáticamente ni desde .env")

AM_HEADERS = {
    "Authorization": f"Bearer {AM_BEARER_TOKEN}",
    "Music-User-Token": AM_USER_TOKEN,
    "Origin": "https://music.apple.com",
    "Referer": "https://music.apple.com/",
    "Content-Type": "application/json",
}


def load_cache():
    if os.path.exists(CACHE_FILE):
        with open(CACHE_FILE, "r") as f:
            return json.load(f)
    return {
        "isrc_to_am": {},
        "isrc_to_tidal": {},
        "am_song_to_meta": {},
        "upc_to_am": {},
        "upc_to_tidal": {},
        "am_album_to_meta": {},
    }


def save_cache(cache):
    with open(CACHE_FILE, "w") as f:
        json.dump(cache, f)


def send_token_expired_email(status_code):
    if not SMTP_EMAIL or not SMTP_APP_PASSWORD or not ALERT_TO_EMAIL:
        print("Aviso: faltan variables SMTP en .env, no se pudo enviar el email.", flush=True)
        return

    msg = EmailMessage()
    msg["Subject"] = "Token de Apple Music caducado (Tidal <-> Apple Music)"
    msg["From"] = SMTP_EMAIL
    msg["To"] = ALERT_TO_EMAIL
    msg.set_content(
        f"La sincronización entre Tidal y Apple Music ha fallado con error HTTP {status_code}.\n\n"
        "El token de usuario de Apple Music (AM_USER_TOKEN) ha caducado o no es válido.\n"
        "Actualiza AM_USER_TOKEN en ~/tidaltoapple/.env en la Raspberry Pi."
    )

    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=15) as smtp:
        smtp.login(SMTP_EMAIL, SMTP_APP_PASSWORD)
        smtp.send_message(msg)
    print(f"Email de aviso enviado a {ALERT_TO_EMAIL}.", flush=True)


def am_request(method, url, **kwargs):
    r = requests.request(method, url, headers=AM_HEADERS, timeout=20, **kwargs)
    if r.status_code in (401, 403):
        r.raise_for_status()
    return r


def get_tidal_session():
    session = tidalapi.Session()
    if os.path.exists(TIDAL_SESSION_FILE):
        with open(TIDAL_SESSION_FILE, "r") as f:
            data = json.load(f)
        expiry = datetime.fromisoformat(data["expiry_time"]) if data.get("expiry_time") else None
        session.load_oauth_session(
            data["token_type"],
            data["access_token"],
            data["refresh_token"],
            expiry,
        )
        if session.check_login():
            return session

    print("Iniciando sesión en Tidal...", flush=True)
    session.login_oauth_simple()
    with open(TIDAL_SESSION_FILE, "w") as f:
        json.dump(
            {
                "token_type": session.token_type,
                "access_token": session.access_token,
                "refresh_token": session.refresh_token,
                "expiry_time": session.expiry_time.isoformat() if session.expiry_time else None,
            },
            f,
        )
    return session


# --- APPLE MUSIC HELPERS ---

def am_paginate(url):
    items = []
    while url:
        r = am_request("GET", url)
        if r.status_code == 404:
            return items
        r.raise_for_status()
        data = r.json()
        items.extend(data.get("data", []))
        next_url = data.get("next")
        url = f"https://amp-api.music.apple.com{next_url}" if next_url else None
        time.sleep(0.15)
    return items


def extract_am_catalog_id(item):
    play_params = item.get("attributes", {}).get("playParams", {})
    cid = play_params.get("catalogId") or play_params.get("id")
    return str(cid) if cid and not str(cid).startswith(("i.", "l.")) else None


def enrich_am_songs_meta(catalog_ids, cache):
    missing = [cid for cid in catalog_ids if cid and cid not in cache["am_song_to_meta"]]
    for i in range(0, len(missing), 100):
        batch = missing[i : i + 100]
        url = f"https://amp-api.music.apple.com/v1/catalog/{STOREFRONT}/songs?ids={','.join(batch)}"
        r = am_request("GET", url)
        if r.status_code == 200:
            for s in r.json().get("data", []):
                attrs = s.get("attributes", {})
                cache["am_song_to_meta"][str(s["id"])] = {
                    "isrc": attrs.get("isrc"),
                    "name": attrs.get("name", ""),
                    "artist": attrs.get("artistName", ""),
                }
        for cid in batch:
            cache["am_song_to_meta"].setdefault(cid, None)
        time.sleep(0.2)


def enrich_am_albums_meta(catalog_ids, cache):
    missing = [cid for cid in catalog_ids if cid and cid not in cache["am_album_to_meta"]]
    for i in range(0, len(missing), 100):
        batch = missing[i : i + 100]
        url = f"https://amp-api.music.apple.com/v1/catalog/{STOREFRONT}/albums?ids={','.join(batch)}"
        r = am_request("GET", url)
        if r.status_code == 200:
            for a in r.json().get("data", []):
                attrs = a.get("attributes", {})
                cache["am_album_to_meta"][str(a["id"])] = {
                    "upc": attrs.get("upc"),
                    "name": attrs.get("name", ""),
                    "artist": attrs.get("artistName", ""),
                }
        for cid in batch:
            cache["am_album_to_meta"].setdefault(cid, None)
        time.sleep(0.2)


def find_am_song_by_isrc(isrc, cache):
    if not isrc:
        return None
    if isrc in cache["isrc_to_am"]:
        return cache["isrc_to_am"][isrc]
    url = f"https://amp-api.music.apple.com/v1/catalog/{STOREFRONT}/songs?filter[isrc]={isrc}"
    r = am_request("GET", url)
    am_id = None
    if r.status_code == 200:
        songs = r.json().get("data", [])
        if songs:
            am_id = str(songs[0]["id"])
    cache["isrc_to_am"][isrc] = am_id
    time.sleep(0.15)
    return am_id


def find_am_album_by_upc(upc, cache):
    if not upc:
        return None
    if upc in cache["upc_to_am"]:
        return cache["upc_to_am"][upc]
    url = f"https://amp-api.music.apple.com/v1/catalog/{STOREFRONT}/albums?filter[upc]={upc}"
    r = am_request("GET", url)
    am_id = None
    if r.status_code == 200:
        albums = r.json().get("data", [])
        if albums:
            am_id = str(albums[0]["id"])
    cache["upc_to_am"][upc] = am_id
    time.sleep(0.15)
    return am_id


def add_to_am_library(resource_type, ids):
    for i in range(0, len(ids), 25):
        batch = ids[i : i + 25]
        url = f"https://amp-api.music.apple.com/v1/me/library?ids[{resource_type}]={','.join(batch)}"
        r = am_request("POST", url)
        if r.status_code >= 500:
            time.sleep(2)
            r = am_request("POST", url)
        if r.status_code >= 500:
            print(f"  Aviso: lote de {resource_type} con error {r.status_code}, probando uno a uno...", flush=True)
            for item_id in batch:
                r_one = am_request("POST", f"https://amp-api.music.apple.com/v1/me/library?ids[{resource_type}]={item_id}")
                if r_one.status_code >= 500:
                    print(f"    Omitido {resource_type} {item_id} (HTTP {r_one.status_code})", flush=True)
                else:
                    r_one.raise_for_status()
                time.sleep(0.3)
        else:
            r.raise_for_status()
        time.sleep(0.5)


def create_am_playlist(name):
    url = "https://amp-api.music.apple.com/v1/me/library/playlists"
    r = am_request("POST", url, json={"attributes": {"name": name}})
    r.raise_for_status()
    time.sleep(2)
    return r.json()["data"][0]["id"]


def delete_am_playlist(playlist_id):
    url = f"https://amp-api.music.apple.com/v1/me/library/playlists/{playlist_id}"
    r = am_request("DELETE", url)
    if r.status_code not in (200, 204):
        print(f"  No se pudo borrar la playlist {playlist_id} (HTTP {r.status_code}).", flush=True)
        return False
    time.sleep(0.3)
    return True


def add_tracks_to_am_playlist(playlist_id, song_ids):
    url = f"https://amp-api.music.apple.com/v1/me/library/playlists/{playlist_id}/tracks"
    for i in range(0, len(song_ids), 25):
        batch_ids = song_ids[i : i + 25]
        batch = [{"id": sid, "type": "songs"} for sid in batch_ids]
        r = am_request("POST", url, json={"data": batch})
        if r.status_code in (400, 404) or r.status_code >= 500:
            time.sleep(3)
            r = am_request("POST", url, json={"data": batch})
        if r.status_code in (400, 404) or r.status_code >= 500:
            print(f"  Aviso: lote con error {r.status_code}, probando canción a canción...", flush=True)
            for sid in batch_ids:
                r_one = am_request("POST", url, json={"data": [{"id": sid, "type": "songs"}]})
                if r_one.status_code in (400, 404) or r_one.status_code >= 500:
                    print(f"    Omitida canción {sid} (HTTP {r_one.status_code})", flush=True)
                else:
                    r_one.raise_for_status()
                time.sleep(0.3)
        else:
            r.raise_for_status()
        time.sleep(0.5)


# --- TIDAL SEARCH HELPERS ---

def find_tidal_track(tidal, meta, cache):
    if not meta:
        return None
    isrc = meta.get("isrc")
    if isrc and isrc in cache["isrc_to_tidal"]:
        return cache["isrc_to_tidal"][isrc]

    query = f"{meta.get('name', '')} {meta.get('artist', '')}".strip()
    if not query:
        return None

    found_id = None
    try:
        res = tidal.search(query, models=[tidalapi.media.Track], limit=10)
        tracks = res.get("tracks", [])
        if isrc:
            for t in tracks:
                if getattr(t, "isrc", None) == isrc:
                    found_id = t.id
                    break
        if not found_id and tracks:
            found_id = tracks[0].id
    except Exception:
        pass

    if isrc:
        cache["isrc_to_tidal"][isrc] = found_id
    time.sleep(0.15)
    return found_id


def find_tidal_album(tidal, meta, cache):
    if not meta:
        return None
    upc = meta.get("upc")
    if upc and upc in cache["upc_to_tidal"]:
        return cache["upc_to_tidal"][upc]

    query = f"{meta.get('name', '')} {meta.get('artist', '')}".strip()
    if not query:
        return None

    found_id = None
    try:
        res = tidal.search(query, models=[tidalapi.media.Album], limit=10)
        albums = res.get("albums", [])
        if upc:
            for a in albums:
                if getattr(a, "upc", None) == upc:
                    found_id = a.id
                    break
        if not found_id and albums:
            found_id = albums[0].id
    except Exception:
        pass

    if upc:
        cache["upc_to_tidal"][upc] = found_id
    time.sleep(0.15)
    return found_id


# --- BLOQUES DE SINCRONIZACIÓN ---

def sync_playlists_tidal_to_am(tidal, cache):
    print("\n=== Sincronizando Playlists (Tidal -> Apple Music) ===", flush=True)
    am_pl_items = am_paginate("https://amp-api.music.apple.com/v1/me/library/playlists?limit=100")
    am_playlists = {pl["attributes"]["name"]: pl["id"] for pl in am_pl_items}
    tidal_playlists = tidal.user.playlists()
    tidal_names = {tpl.name for tpl in tidal_playlists}

    for tpl in tidal_playlists:
        name = tpl.name
        print(f"Playlist: {name}", flush=True)

        if name in am_playlists:
            am_id = am_playlists[name]
            am_tracks_raw = am_paginate(
                f"https://amp-api.music.apple.com/v1/me/library/playlists/{am_id}/tracks?limit=100"
            )
            am_cids_set = {c for c in (extract_am_catalog_id(t) for t in am_tracks_raw) if c}
        else:
            am_id = create_am_playlist(name)
            am_cids_set = set()

        to_add_am = []
        for t in tpl.tracks():
            am_song_id = find_am_song_by_isrc(getattr(t, "isrc", None), cache)
            if am_song_id and am_song_id not in am_cids_set:
                to_add_am.append(am_song_id)
                am_cids_set.add(am_song_id)

        if to_add_am:
            add_tracks_to_am_playlist(am_id, to_add_am)
            print(f"  -> AM: +{len(to_add_am)} canciones", flush=True)
        else:
            print("  Sin cambios.", flush=True)

    if tidal_names:
        for pl in am_pl_items:
            attrs = pl.get("attributes", {})
            name = attrs.get("name", "")
            can_edit = attrs.get("canEdit", True)
            if name not in tidal_names and can_edit:
                print(f"Borrando en AM (no está en Tidal): {name}", flush=True)
                delete_am_playlist(pl["id"])


def sync_favorite_tracks(tidal, cache):
    print("\n=== Sincronizando Canciones Favoritas (Tidal <-> Apple Music) ===", flush=True)
    tidal_favs = tidal.user.favorites.tracks()
    tidal_ids_set = {t.id for t in tidal_favs}

    am_songs_raw = am_paginate("https://amp-api.music.apple.com/v1/me/library/songs?limit=100")
    am_cids = [extract_am_catalog_id(s) for s in am_songs_raw]
    am_cids_set = {c for c in am_cids if c}
    enrich_am_songs_meta(list(am_cids_set), cache)

    to_add_am = []
    for t in tidal_favs:
        am_song_id = find_am_song_by_isrc(getattr(t, "isrc", None), cache)
        if am_song_id and am_song_id not in am_cids_set:
            to_add_am.append(am_song_id)
            am_cids_set.add(am_song_id)
    if to_add_am:
        add_to_am_library("songs", to_add_am)
        print(f"  -> AM: +{len(to_add_am)} canciones", flush=True)

    added_tidal = 0
    for cid in am_cids:
        if not cid:
            continue
        meta = cache["am_song_to_meta"].get(cid)
        tid = find_tidal_track(tidal, meta, cache)
        if tid and tid not in tidal_ids_set:
            tidal.user.favorites.add_track(tid)
            tidal_ids_set.add(tid)
            added_tidal += 1
            time.sleep(0.15)
    if added_tidal:
        print(f"  -> Tidal: +{added_tidal} canciones", flush=True)


def sync_favorite_albums(tidal, cache):
    print("\n=== Sincronizando Álbumes (Tidal <-> Apple Music) ===", flush=True)
    tidal_albums = tidal.user.favorites.albums()
    tidal_ids_set = {a.id for a in tidal_albums}

    am_albums_raw = am_paginate("https://amp-api.music.apple.com/v1/me/library/albums?limit=100")
    am_cids = [extract_am_catalog_id(a) for a in am_albums_raw]
    am_cids_set = {c for c in am_cids if c}
    enrich_am_albums_meta(list(am_cids_set), cache)

    to_add_am = []
    for a in tidal_albums:
        am_album_id = find_am_album_by_upc(getattr(a, "upc", None), cache)
        if am_album_id and am_album_id not in am_cids_set:
            to_add_am.append(am_album_id)
            am_cids_set.add(am_album_id)
    if to_add_am:
        add_to_am_library("albums", to_add_am)
        print(f"  -> AM: +{len(to_add_am)} álbumes", flush=True)

    added_tidal = 0
    for cid in am_cids:
        if not cid:
            continue
        meta = cache["am_album_to_meta"].get(cid)
        tid = find_tidal_album(tidal, meta, cache)
        if tid and tid not in tidal_ids_set:
            tidal.user.favorites.add_album(tid)
            tidal_ids_set.add(tid)
            added_tidal += 1
            time.sleep(0.15)
    if added_tidal:
        print(f"  -> Tidal: +{added_tidal} álbumes", flush=True)


def sync_all():
    cache = load_cache()
    try:
        tidal = get_tidal_session()
        sync_playlists_tidal_to_am(tidal, cache)
        sync_favorite_tracks(tidal, cache)
        sync_favorite_albums(tidal, cache)
        print("\nSincronización completada.", flush=True)
    finally:
        save_cache(cache)


if __name__ == "__main__":
    try:
        sync_all()
    except requests.exceptions.HTTPError as e:
        status = e.response.status_code if e.response is not None else None
        if status in (401, 403):
            print(f"Error {status}: el token de Apple Music ha caducado.", flush=True)
            send_token_expired_email(status)
            sys.exit(1)
        raise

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

AM_USER_TOKEN = os.getenv("AM_USER_TOKEN")
STOREFRONT = os.getenv("STOREFRONT", "es")
SMTP_EMAIL = os.getenv("SMTP_EMAIL")
SMTP_APP_PASSWORD = os.getenv("SMTP_APP_PASSWORD")
ALERT_TO_EMAIL = os.getenv("ALERT_TO_EMAIL", SMTP_EMAIL)
ERROR_EMAIL_THRESHOLD = int(os.getenv("ERROR_EMAIL_THRESHOLD", "5"))

TIDAL_SESSION_FILE = os.path.join(BASE_DIR, "tidal_session.json")
CACHE_FILE = os.path.join(BASE_DIR, "match_cache.json")

if not AM_USER_TOKEN:
    raise ValueError("Falta AM_USER_TOKEN en el archivo .env")


class TokenExpiredError(Exception):
    def __init__(self, status_code):
        super().__init__(f"Apple Music token expired (HTTP {status_code})")
        self.status_code = status_code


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
    tmp_file = CACHE_FILE + ".tmp"
    with open(tmp_file, "w") as f:
        json.dump(cache, f)
    os.replace(tmp_file, CACHE_FILE)


def send_email(subject, body):
    if not SMTP_EMAIL or not SMTP_APP_PASSWORD or not ALERT_TO_EMAIL:
        print("Aviso: faltan variables SMTP en .env, no se pudo enviar el email.", flush=True)
        return
    try:
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = SMTP_EMAIL
        msg["To"] = ALERT_TO_EMAIL
        msg.set_content(body)
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=15) as smtp:
            smtp.login(SMTP_EMAIL, SMTP_APP_PASSWORD)
            smtp.send_message(msg)
        print(f"Email enviado a {ALERT_TO_EMAIL}: {subject}", flush=True)
    except Exception as e:
        print(f"Error al enviar email: {e}", flush=True)


def send_token_expired_email(status_code):
    send_email(
        "Token de Apple Music caducado (Tidal <-> Apple Music)",
        f"La sincronización entre Tidal y Apple Music ha fallado con error HTTP {status_code}.\n\n"
        "El token de usuario de Apple Music (AM_USER_TOKEN) ha caducado o no es válido.\n"
        "Actualiza AM_USER_TOKEN en ~/tidaltoapple/.env en la Raspberry Pi.",
    )


def send_summary_email(stats, errors):
    lines = [
        "Resumen de la última sincronización Tidal <-> Apple Music:",
        f"- Canciones añadidas a playlists de AM: {stats['pl_tracks_am']}",
        f"- Playlists borradas en AM: {stats['pl_deleted_am']}",
        f"- Favoritas añadidas a AM: {stats['fav_tracks_am']}",
        f"- Favoritas añadidas a Tidal: {stats['fav_tracks_tidal']}",
        f"- Álbumes añadidos a AM: {stats['albums_am']}",
        f"- Álbumes añadidos a Tidal: {stats['albums_tidal']}",
        f"- Total de errores/omisiones: {len(errors)}",
        "",
        "Detalle de errores (máximo 50):",
    ]
    for err in errors[:50]:
        lines.append(f"  * {err}")
    if len(errors) > 50:
        lines.append(f"  ... y {len(errors) - 50} más (revisa ~/tidaltoapple/ultima_sync.log).")

    send_email(
        f"Aviso sincronización música: {len(errors)} errores",
        "\n".join(lines),
    )


def am_request(method, url, retries=2, **kwargs):
    last_exc = None
    for attempt in range(retries + 1):
        try:
            r = requests.request(method, url, headers=AM_HEADERS, timeout=20, **kwargs)
            if r.status_code in (401, 403):
                raise TokenExpiredError(r.status_code)
            if r.status_code == 429 and attempt < retries:
                wait = int(r.headers.get("Retry-After", "5"))
                time.sleep(min(wait, 30))
                continue
            if r.status_code >= 500 and attempt < retries:
                time.sleep(2 * (attempt + 1))
                continue
            return r
        except TokenExpiredError:
            raise
        except requests.exceptions.RequestException as e:
            last_exc = e
            if attempt < retries:
                time.sleep(2 * (attempt + 1))
                continue
    raise last_exc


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

def am_paginate(url, errors):
    items = []
    while url:
        try:
            r = am_request("GET", url)
        except TokenExpiredError:
            raise
        except Exception as e:
            errors.append(f"Error de red paginando AM ({url}): {e}")
            break
        if r.status_code == 404:
            return items
        if r.status_code != 200:
            errors.append(f"Error HTTP {r.status_code} leyendo AM ({url})")
            break
        data = r.json()
        items.extend(data.get("data", []))
        next_url = data.get("next")
        if next_url:
            sep = "&" if "?" in next_url else "?"
            url = f"https://amp-api.music.apple.com{next_url}" + ("" if "include=catalog" in next_url else f"{sep}include=catalog")
        else:
            url = None
        time.sleep(0.15)
    return items


def normalize_text(text):
    if not text:
        return ""
    return re.sub(r"[^a-z0-9]", "", text.lower())


def extract_am_catalog_id(item):
    cid = item.get("attributes", {}).get("playParams", {}).get("catalogId")
    if cid:
        return cid
    rel_data = item.get("relationships", {}).get("catalog", {}).get("data", [])
    if rel_data:
        return rel_data[0].get("id")
    return None

def enrich_am_songs_meta(catalog_ids, cache, errors):
    missing = [cid for cid in catalog_ids if cid and cid not in cache["am_song_to_meta"]]
    for i in range(0, len(missing), 100):
        batch = missing[i : i + 100]
        url = f"https://amp-api.music.apple.com/v1/catalog/{STOREFRONT}/songs?ids={','.join(batch)}"
        try:
            r = am_request("GET", url)
            if r.status_code == 200:
                for s in r.json().get("data", []):
                    attrs = s.get("attributes", {})
                    cache["am_song_to_meta"][str(s["id"])] = {
                        "isrc": attrs.get("isrc"),
                        "name": attrs.get("name", ""),
                        "artist": attrs.get("artistName", ""),
                    }
        except TokenExpiredError:
            raise
        except Exception as e:
            errors.append(f"Error obteniendo metadatos de canciones AM: {e}")
        for cid in batch:
            cache["am_song_to_meta"].setdefault(cid, None)
        time.sleep(0.2)


def enrich_am_albums_meta(catalog_ids, cache, errors):
    missing = [cid for cid in catalog_ids if cid and cid not in cache["am_album_to_meta"]]
    for i in range(0, len(missing), 100):
        batch = missing[i : i + 100]
        url = f"https://amp-api.music.apple.com/v1/catalog/{STOREFRONT}/albums?ids={','.join(batch)}"
        try:
            r = am_request("GET", url)
            if r.status_code == 200:
                for a in r.json().get("data", []):
                    attrs = a.get("attributes", {})
                    cache["am_album_to_meta"][str(a["id"])] = {
                        "upc": attrs.get("upc"),
                        "name": attrs.get("name", ""),
                        "artist": attrs.get("artistName", ""),
                    }
        except TokenExpiredError:
            raise
        except Exception as e:
            errors.append(f"Error obteniendo metadatos de álbumes AM: {e}")
        for cid in batch:
            cache["am_album_to_meta"].setdefault(cid, None)
        time.sleep(0.2)


def find_am_song_by_isrc(isrc, cache, errors):
    if not isrc:
        return None
    if isrc in cache["isrc_to_am"]:
        return cache["isrc_to_am"][isrc]
    url = f"https://amp-api.music.apple.com/v1/catalog/{STOREFRONT}/songs?filter[isrc]={isrc}"
    am_id = None
    try:
        r = am_request("GET", url)
        if r.status_code == 200:
            songs = r.json().get("data", [])
            if songs:
                am_id = str(songs[0]["id"])
    except TokenExpiredError:
        raise
    except Exception as e:
        errors.append(f"Error buscando ISRC {isrc} en AM: {e}")
        return None
    cache["isrc_to_am"][isrc] = am_id
    time.sleep(0.15)
    return am_id


def find_am_album_by_upc(upc, cache, errors):
    if not upc:
        return None
    if upc in cache["upc_to_am"]:
        return cache["upc_to_am"][upc]
    url = f"https://amp-api.music.apple.com/v1/catalog/{STOREFRONT}/albums?filter[upc]={upc}"
    am_id = None
    try:
        r = am_request("GET", url)
        if r.status_code == 200:
            albums = r.json().get("data", [])
            if albums:
                am_id = str(albums[0]["id"])
    except TokenExpiredError:
        raise
    except Exception as e:
        errors.append(f"Error buscando UPC {upc} en AM: {e}")
        return None
    cache["upc_to_am"][upc] = am_id
    time.sleep(0.15)
    return am_id


def add_to_am_library(resource_type, ids, errors):
    added = 0
    for i in range(0, len(ids), 25):
        batch = ids[i : i + 25]
        url = f"https://amp-api.music.apple.com/v1/me/library?ids[{resource_type}]={','.join(batch)}"
        try:
            r = am_request("POST", url)
            if r.status_code in (200, 201, 202, 204):
                added += len(batch)
                time.sleep(0.5)
                continue
        except TokenExpiredError:
            raise
        except Exception:
            pass

        print(f"  Aviso: fallo en lote de {resource_type}, probando uno a uno...", flush=True)
        for item_id in batch:
            try:
                r_one = am_request("POST", f"https://amp-api.music.apple.com/v1/me/library?ids[{resource_type}]={item_id}")
                if r_one.status_code in (200, 201, 202, 204):
                    added += 1
                else:
                    msg = f"Omitido {resource_type} {item_id} en biblioteca AM (HTTP {r_one.status_code})"
                    print(f"    {msg}", flush=True)
                    errors.append(msg)
            except TokenExpiredError:
                raise
            except Exception as e:
                msg = f"Omitido {resource_type} {item_id} en biblioteca AM ({e})"
                print(f"    {msg}", flush=True)
                errors.append(msg)
            time.sleep(0.3)
        time.sleep(0.5)
    return added


def create_am_playlist(name):
    url = "https://amp-api.music.apple.com/v1/me/library/playlists"
    r = am_request("POST", url, json={"attributes": {"name": name}})
    r.raise_for_status()
    time.sleep(2)
    return r.json()["data"][0]["id"]


def delete_am_playlist(playlist_id, name, errors):
    url = f"https://amp-api.music.apple.com/v1/me/library/playlists/{playlist_id}"
    try:
        r = am_request("DELETE", url)
        if r.status_code not in (200, 204):
            msg = f"No se pudo borrar la playlist '{name}' en AM (HTTP {r.status_code})"
            print(f"  {msg}", flush=True)
            errors.append(msg)
            return False
        time.sleep(0.3)
        return True
    except TokenExpiredError:
        raise
    except Exception as e:
        msg = f"Error borrando playlist '{name}' en AM: {e}"
        print(f"  {msg}", flush=True)
        errors.append(msg)
        return False


def add_tracks_to_am_playlist(playlist_id, playlist_name, song_ids, errors):
    url = f"https://amp-api.music.apple.com/v1/me/library/playlists/{playlist_id}/tracks"
    added = 0
    for i in range(0, len(song_ids), 25):
        batch_ids = song_ids[i : i + 25]
        batch = [{"id": sid, "type": "songs"} for sid in batch_ids]
        try:
            r = am_request("POST", url, json={"data": batch})
            if r.status_code in (200, 201, 202, 204):
                added += len(batch_ids)
                time.sleep(0.5)
                continue
        except TokenExpiredError:
            raise
        except Exception:
            pass

        print(f"  Aviso: fallo en lote de '{playlist_name}', probando canción a canción...", flush=True)
        for sid in batch_ids:
            try:
                r_one = am_request("POST", url, json={"data": [{"id": sid, "type": "songs"}]})
                if r_one.status_code in (200, 201, 202, 204):
                    added += 1
                else:
                    msg = f"Playlist '{playlist_name}': omitida canción {sid} (HTTP {r_one.status_code})"
                    print(f"    {msg}", flush=True)
                    errors.append(msg)
            except TokenExpiredError:
                raise
            except Exception as e:
                msg = f"Playlist '{playlist_name}': omitida canción {sid} ({e})"
                print(f"    {msg}", flush=True)
                errors.append(msg)
            time.sleep(0.3)
        time.sleep(0.5)
    return added


# --- TIDAL SEARCH HELPERS ---

def tidal_paginate(fetch_fn, limit=100):
    items = []
    offset = 0
    while True:
        try:
            batch = fetch_fn(limit=limit, offset=offset)
        except TypeError:
            return fetch_fn()
        if not batch:
            break
        items.extend(batch)
        if len(batch) < limit:
            break
        offset += len(batch)
        time.sleep(0.15)
    return items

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

def am_fetch_recently_added(errors, max_items=100):
    items = []
    url = "https://amp-api.music.apple.com/v1/me/library/recently-added?limit=25&include=catalog"
    while url and len(items) < max_items:
        r = am_request("GET", url)
        if r is None:
            errors.append(f"Error de red/timeout en {url}")
            break
        if r.status_code != 200:
            errors.append(f"HTTP {r.status_code} en {url}")
            break
        data = r.json()
        batch = data.get("data", [])
        if not batch:
            break
        items.extend(batch)
        next_url = data.get("next")
        url = f"https://amp-api.music.apple.com{next_url}" if next_url else None
        time.sleep(0.2)
    return items[:max_items]


def tidal_recent(fetch_fn, limit=50):
    try:
        from tidalapi.types import ItemOrder, OrderDirection
        return fetch_fn(limit=limit, offset=0, order=ItemOrder.Date, order_direction=OrderDirection.Descending)
    except (ImportError, AttributeError, TypeError):
        try:
            return fetch_fn(limit=limit, offset=0)
        except TypeError:
            return fetch_fn()


def sync_playlists_tidal_to_am(tidal, cache, stats, errors, full_sync=False):
    print("\n=== Sincronizando Playlists (Tidal -> Apple Music) ===", flush=True)
    am_pl_items = am_paginate("https://amp-api.music.apple.com/v1/me/library/playlists?limit=100", errors)
    am_playlists = {pl["attributes"]["name"]: pl["id"] for pl in am_pl_items}
    tidal_playlists = tidal_paginate(tidal.user.playlists, limit=50)
    tidal_names = {tpl.name for tpl in tidal_playlists}

    for tpl in tidal_playlists:
        name = tpl.name
        print(f"Playlist: {name}", flush=True)
        try:
            last_updated = str(getattr(tpl, "last_updated", "") or "")
            pl_cache = cache.setdefault("playlist_updated", {})
            if not full_sync and name in am_playlists and last_updated and pl_cache.get(name) == last_updated:
                print("  Sin cambios (sin modificaciones desde última sync).", flush=True)
                continue

            if name in am_playlists:
                am_id = am_playlists[name]
                am_tracks_raw = am_paginate(
                    f"https://amp-api.music.apple.com/v1/me/library/playlists/{am_id}/tracks?limit=100",
                    errors,
                )
                am_cids_set = {c for c in (extract_am_catalog_id(t) for t in am_tracks_raw) if c}
                enrich_am_songs_meta(list(am_cids_set), cache, errors)
                am_isrcs_set = {
                    cache["am_song_to_meta"][c]["isrc"]
                    for c in am_cids_set
                    if cache["am_song_to_meta"].get(c) and cache["am_song_to_meta"][c].get("isrc")
                }
                am_name_artist_set = {
                    (
                        normalize_text(t.get("attributes", {}).get("name", "")),
                        normalize_text(t.get("attributes", {}).get("artistName", "")),
                    )
                    for t in am_tracks_raw
                }
            else:
                am_id = create_am_playlist(name)
                am_cids_set = set()
                am_isrcs_set = set()
                am_name_artist_set = set()

            to_add_am = []
            for t in tidal_paginate(tpl.tracks, limit=100):
                isrc = getattr(t, "isrc", None)
                t_name = normalize_text(getattr(t, "name", ""))
                t_artist = normalize_text(getattr(getattr(t, "artist", None), "name", ""))

                if isrc and isrc in am_isrcs_set:
                    continue
                if t_name and (t_name, t_artist) in am_name_artist_set:
                    continue

                am_song_id = find_am_song_by_isrc(isrc, cache, errors)
                if am_song_id and am_song_id not in am_cids_set:
                    to_add_am.append(am_song_id)
                    am_cids_set.add(am_song_id)
                    if isrc:
                        am_isrcs_set.add(isrc)
                    if t_name:
                        am_name_artist_set.add((t_name, t_artist))

            if to_add_am:
                added = add_tracks_to_am_playlist(am_id, name, to_add_am, errors)
                stats["pl_tracks_am"] += added
                print(f"  -> AM: +{added} canciones", flush=True)
            else:
                print("  Sin cambios.", flush=True)
        except TokenExpiredError:
            raise
        except Exception as e:
            msg = f"Error procesando playlist '{name}': {e}"
            print(f"  {msg}", flush=True)
            errors.append(msg)
        else:
            if last_updated:
                pl_cache[name] = last_updated
        finally:
            save_cache(cache)

    if tidal_names:
        for pl in am_pl_items:
            attrs = pl.get("attributes", {})
            name = attrs.get("name", "")
            can_edit = attrs.get("canEdit", True)
            if name not in tidal_names and can_edit:
                print(f"Borrando en AM (no está en Tidal): {name}", flush=True)
                if delete_am_playlist(pl["id"], name, errors):
                    stats["pl_deleted_am"] += 1


def sync_favorite_tracks(tidal, cache, stats, errors, full_sync=False):
    print("\n=== Sincronizando Canciones Favoritas (Tidal <-> Apple Music) ===", flush=True)
    known_tidal = set(cache.setdefault("known_tidal_tracks", []))

    if full_sync:
        tidal_favs = tidal_paginate(tidal.user.favorites.tracks, limit=100)
        tidal_ids_set = {t.id for t in tidal_favs}
        known_tidal.update(tidal_ids_set)
        print(f"  [COMPLETO] Leídas {len(tidal_favs)} favoritas en Tidal. Leyendo biblioteca de Apple Music...", flush=True)
        am_songs_raw = am_paginate("https://amp-api.music.apple.com/v1/me/library/songs?limit=100", errors)
        am_cids = [extract_am_catalog_id(s) for s in am_songs_raw]
        am_cids_set = {c for c in am_cids if c}
    else:
        tidal_favs = tidal_recent(tidal.user.favorites.tracks, limit=100)
        tidal_ids_set = {t.id for t in tidal_favs} | known_tidal
        print(f"  [INCREMENTAL] Leídas {len(tidal_favs)} favoritas recientes en Tidal. Leyendo recientes en AM...", flush=True)
        recent_am = am_fetch_recently_added(errors, max_items=100)
        am_songs_raw = [x for x in recent_am if x.get("type") == "library-songs"]
        am_cids = [extract_am_catalog_id(s) for s in am_songs_raw]
        am_cids_set = {c for c in am_cids if c} | set(cache.get("am_song_to_meta", {}).keys())

    print(f"  Leídas {len([c for c in am_cids if c])} canciones en AM. Obteniendo metadatos faltantes...", flush=True)
    enrich_am_songs_meta([c for c in am_cids if c], cache, errors)
    save_cache(cache)

    to_add_am = []
    total_t = len(tidal_favs)
    for idx, t in enumerate(tidal_favs, 1):
        am_song_id = find_am_song_by_isrc(getattr(t, "isrc", None), cache, errors)
        if am_song_id and am_song_id not in am_cids_set:
            to_add_am.append(am_song_id)
            am_cids_set.add(am_song_id)
        if idx % 50 == 0 or idx == total_t:
            save_cache(cache)
            print(f"  [Tidal -> AM] Revisadas {idx}/{total_t} favoritas ({len(to_add_am)} pendientes de añadir)...", flush=True)
    if to_add_am:
        added = add_to_am_library("songs", to_add_am, errors)
        stats["fav_tracks_am"] += added
        print(f"  -> AM: +{added} canciones añadidas", flush=True)
    else:
        print("  -> AM: Sin cambios.", flush=True)

    added_tidal = 0
    valid_am_cids = [c for c in am_cids if c]
    total_a = len(valid_am_cids)
    for idx, cid in enumerate(valid_am_cids, 1):
        meta = cache["am_song_to_meta"].get(cid)
        tid = find_tidal_track(tidal, meta, cache)
        if tid and tid not in tidal_ids_set:
            try:
                tidal.user.favorites.add_track(tid)
                tidal_ids_set.add(tid)
                known_tidal.add(tid)
                added_tidal += 1
            except Exception as e:
                errors.append(f"Error añadiendo canción {tid} a favoritas de Tidal: {e}")
            time.sleep(0.15)
        if idx % 50 == 0 or idx == total_a:
            cache["known_tidal_tracks"] = list(known_tidal)
            save_cache(cache)
            print(f"  [AM -> Tidal] Revisadas {idx}/{total_a} canciones (+{added_tidal} añadidas)...", flush=True)
    cache["known_tidal_tracks"] = list(known_tidal)
    save_cache(cache)
    if added_tidal:
        stats["fav_tracks_tidal"] += added_tidal
        print(f"  -> Tidal: +{added_tidal} canciones añadidas", flush=True)
    else:
        print("  -> Tidal: Sin cambios.", flush=True)

def sync_favorite_albums(tidal, cache, stats, errors, full_sync=False):
    print("\n=== Sincronizando Álbumes (Tidal <-> Apple Music) ===", flush=True)
    known_tidal = set(cache.setdefault("known_tidal_albums", []))

    if full_sync:
        tidal_albums = tidal_paginate(tidal.user.favorites.albums, limit=50)
        tidal_ids_set = {a.id for a in tidal_albums}
        known_tidal.update(tidal_ids_set)
        print(f"  [COMPLETO] Leídos {len(tidal_albums)} álbumes en Tidal. Leyendo biblioteca de Apple Music...", flush=True)
        am_albums_raw = am_paginate("https://amp-api.music.apple.com/v1/me/library/albums?limit=100", errors)
        am_cids = [extract_am_catalog_id(a) for a in am_albums_raw]
        am_cids_set = {c for c in am_cids if c}
    else:
        tidal_albums = tidal_recent(tidal.user.favorites.albums, limit=50)
        tidal_ids_set = {a.id for a in tidal_albums} | known_tidal
        print(f"  [INCREMENTAL] Leídos {len(tidal_albums)} álbumes recientes en Tidal. Leyendo recientes en AM...", flush=True)
        recent_am = am_fetch_recently_added(errors, max_items=100)
        am_albums_raw = [x for x in recent_am if x.get("type") == "library-albums"]
        am_cids = [extract_am_catalog_id(a) for a in am_albums_raw]
        am_cids_set = {c for c in am_cids if c} | set(cache.get("am_album_to_meta", {}).keys())

    print(f"  Leídos {len([c for c in am_cids if c])} álbumes en AM. Obteniendo metadatos faltantes...", flush=True)
    enrich_am_albums_meta([c for c in am_cids if c], cache, errors)
    save_cache(cache)

    to_add_am = []
    total_t = len(tidal_albums)
    for idx, a in enumerate(tidal_albums, 1):
        am_album_id = find_am_album_by_upc(getattr(a, "upc", None), cache, errors)
        if am_album_id and am_album_id not in am_cids_set:
            to_add_am.append(am_album_id)
            am_cids_set.add(am_album_id)
        if idx % 25 == 0 or idx == total_t:
            save_cache(cache)
            print(f"  [Tidal -> AM] Revisados {idx}/{total_t} álbumes ({len(to_add_am)} pendientes de añadir)...", flush=True)
    if to_add_am:
        added = add_to_am_library("albums", to_add_am, errors)
        stats["albums_am"] += added
        print(f"  -> AM: +{added} álbumes añadidos", flush=True)
    else:
        print("  -> AM: Sin cambios.", flush=True)

    added_tidal = 0
    valid_am_cids = [c for c in am_cids if c]
    total_a = len(valid_am_cids)
    for idx, cid in enumerate(valid_am_cids, 1):
        meta = cache["am_album_to_meta"].get(cid)
        tid = find_tidal_album(tidal, meta, cache)
        if tid and tid not in tidal_ids_set:
            try:
                tidal.user.favorites.add_album(tid)
                tidal_ids_set.add(tid)
                known_tidal.add(tid)
                added_tidal += 1
            except Exception as e:
                errors.append(f"Error añadiendo álbum {tid} a Tidal: {e}")
            time.sleep(0.15)
        if idx % 25 == 0 or idx == total_a:
            cache["known_tidal_albums"] = list(known_tidal)
            save_cache(cache)
            print(f"  [AM -> Tidal] Revisados {idx}/{total_a} álbumes (+{added_tidal} añadidos)...", flush=True)
    cache["known_tidal_albums"] = list(known_tidal)
    save_cache(cache)
    if added_tidal:
        stats["albums_tidal"] += added_tidal
        print(f"  -> Tidal: +{added_tidal} álbumes añadidos", flush=True)
    else:
        print("  -> Tidal: Sin cambios.", flush=True)

def sync_all():
    cache = load_cache()
    stats = {
        "pl_tracks_am": 0,
        "pl_deleted_am": 0,
        "fav_tracks_am": 0,
        "fav_tracks_tidal": 0,
        "albums_am": 0,
        "albums_tidal": 0,
    }
    errors = []
    try:
        tidal = get_tidal_session()
        full_sync = ("--full" in sys.argv) or (datetime.now().weekday() == 6)
        modo = "COMPLETO (domingo o --full)" if full_sync else "INCREMENTAL (diario)"
        print(f"=== Modo de sincronización: {modo} ===", flush=True)
        sync_playlists_tidal_to_am(tidal, cache, stats, errors, full_sync=full_sync)
        sync_favorite_albums(tidal, cache, stats, errors, full_sync=full_sync)
        sync_favorite_tracks(tidal, cache, stats, errors, full_sync=full_sync)
        print(f"\nSincronización completada. Errores/omisiones: {len(errors)}", flush=True)
        if len(errors) >= ERROR_EMAIL_THRESHOLD:
            send_summary_email(stats, errors)
    finally:
        save_cache(cache)


if __name__ == "__main__":
    try:
        sync_all()
    except TokenExpiredError as e:
        print(f"Error {e.status_code}: el token de Apple Music ha caducado.", flush=True)
        send_token_expired_email(e.status_code)
        sys.exit(1)
    except Exception as e:
        print(f"Error crítico inesperado: {e}", flush=True)
        send_email(
            "Error crítico en sincronización Tidal <-> Apple Music",
            f"El script se detuvo por un error inesperado:\n\n{e}\n\nRevisa ~/tidaltoapple/ultima_sync.log.",
        )
        raise

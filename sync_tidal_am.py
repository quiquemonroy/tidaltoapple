import json
import os
import time
from datetime import datetime
import requests
import tidalapi
from dotenv import load_dotenv

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))

AM_BEARER_TOKEN = os.getenv("AM_BEARER_TOKEN")
AM_USER_TOKEN = os.getenv("AM_USER_TOKEN")
STOREFRONT = os.getenv("STOREFRONT", "es")
TIDAL_SESSION_FILE = os.path.join(BASE_DIR, "tidal_session.json")

if not AM_BEARER_TOKEN or not AM_USER_TOKEN:
    raise ValueError("Faltan AM_BEARER_TOKEN o AM_USER_TOKEN en el archivo .env")

AM_HEADERS = {
    "Authorization": f"Bearer {AM_BEARER_TOKEN}",
    "Music-User-Token": AM_USER_TOKEN,
    "Origin": "https://music.apple.com",
    "Referer": "https://music.apple.com/",
    "Content-Type": "application/json",
}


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

    print("Iniciando sesión en Tidal (solo necesario la primera vez)...")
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


def get_am_playlists():
    playlists = {}
    url = "https://amp-api.music.apple.com/v1/me/library/playlists?limit=100"
    while url:
        r = requests.get(url, headers=AM_HEADERS, timeout=15)
        r.raise_for_status()
        data = r.json()
        for pl in data.get("data", []):
            name = pl["attributes"]["name"]
            playlists[name] = pl["id"]
        next_url = data.get("next")
        url = f"https://amp-api.music.apple.com{next_url}" if next_url else None
    return playlists


def create_am_playlist(name):
    url = "https://amp-api.music.apple.com/v1/me/library/playlists"
    payload = {"attributes": {"name": name}}
    r = requests.post(url, headers=AM_HEADERS, json=payload, timeout=15)
    r.raise_for_status()
    return r.json()["data"][0]["id"]


def get_am_playlist_track_ids(playlist_id):
    catalog_ids = set()
    url = f"https://amp-api.music.apple.com/v1/me/library/playlists/{playlist_id}/tracks?limit=100"
    while url:
        r = requests.get(url, headers=AM_HEADERS, timeout=15)
        if r.status_code == 404:
            return catalog_ids
        r.raise_for_status()
        data = r.json()
        for track in data.get("data", []):
            play_params = track.get("attributes", {}).get("playParams", {})
            cid = play_params.get("catalogId") or play_params.get("id")
            if cid:
                catalog_ids.add(str(cid))
        next_url = data.get("next")
        url = f"https://amp-api.music.apple.com{next_url}" if next_url else None
    return catalog_ids


def find_am_song_by_isrc(isrc):
    if not isrc:
        return None
    url = f"https://amp-api.music.apple.com/v1/catalog/{STOREFRONT}/songs?filter[isrc]={isrc}"
    r = requests.get(url, headers=AM_HEADERS, timeout=15)
    if r.status_code != 200:
        return None
    songs = r.json().get("data", [])
    return songs[0]["id"] if songs else None


def add_tracks_to_am_playlist(playlist_id, song_ids):
    url = f"https://amp-api.music.apple.com/v1/me/library/playlists/{playlist_id}/tracks"
    for i in range(0, len(song_ids), 50):
        batch = [{"id": sid, "type": "songs"} for sid in song_ids[i : i + 50]]
        r = requests.post(url, headers=AM_HEADERS, json={"data": batch}, timeout=15)
        r.raise_for_status()
        time.sleep(0.5)


def sync():
    tidal = get_tidal_session()
    am_playlists = get_am_playlists()
    tidal_playlists = tidal.user.playlists()

    for tpl in tidal_playlists:
        name = tpl.name
        print(f"Sincronizando: {name}")

        if name in am_playlists:
            am_id = am_playlists[name]
            existing_ids = get_am_playlist_track_ids(am_id)
        else:
            am_id = create_am_playlist(name)
            existing_ids = set()

        to_add = []
        for track in tpl.tracks():
            am_song_id = find_am_song_by_isrc(getattr(track, "isrc", None))
            if am_song_id and am_song_id not in existing_ids:
                to_add.append(am_song_id)
                existing_ids.add(am_song_id)
            time.sleep(0.2)

        if to_add:
            add_tracks_to_am_playlist(am_id, to_add)
            print(f"  + {len(to_add)} canciones añadidas.")
        else:
            print("  Sin cambios.")


if __name__ == "__main__":
    sync()

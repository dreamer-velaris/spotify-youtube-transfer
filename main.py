from flask import Flask, redirect, url_for, session, request, render_template, jsonify
from google_auth_oauthlib.flow import Flow
from googleapiclient.discovery import build
from werkzeug.middleware.proxy_fix import ProxyFix
from dotenv import load_dotenv
from google.oauth2.credentials import Credentials
import urllib.parse
import requests
import threading
import time
import os

load_dotenv()
transfer_state = {}  # Global in-memory progress tracker

app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY", "default_secret_key")
app.config['PREFERRED_URL_SCHEME'] = 'https'
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1)

# === CONFIG ===
CLIENT_SECRETS_FILE = "client_secret.json"
GOOGLE_SCOPES = [
    "https://www.googleapis.com/auth/userinfo.profile",
    "https://www.googleapis.com/auth/userinfo.email",
    "openid",
    "https://www.googleapis.com/auth/youtube.force-ssl"
]
SPOTIFY_API_BASE = "https://api.spotify.com/v1"
SPOTIFY_AUTH_URL = "https://accounts.spotify.com/authorize"
SPOTIFY_TOKEN_URL = "https://accounts.spotify.com/api/token"


# === HELPERS ===
def get_youtube_credentials():
    from google.oauth2.credentials import Credentials
    creds_dict = session.get('google_creds')
    if not creds_dict:
        raise Exception("Missing Google credentials")
    return Credentials(**creds_dict)

def refresh_spotify_token():
    refresh_token = session.get('spotify_refresh_token')
    if not refresh_token:
        return None
    response = requests.post(SPOTIFY_TOKEN_URL, data={
        'grant_type': 'refresh_token',
        'refresh_token': refresh_token,
        'client_id': os.getenv('SPOTIFY_CLIENT_ID'),
        'client_secret': os.getenv('SPOTIFY_CLIENT_SECRET')
    })
    data = response.json()
    session['spotify_token'] = data.get('access_token')
    return session['spotify_token']

def get_spotify_headers():
    access_token = session.get('spotify_token')
    headers = {"Authorization": f"Bearer {access_token}"}
    test = requests.get(f"{SPOTIFY_API_BASE}/me", headers=headers)
    if test.status_code == 401:
        access_token = refresh_spotify_token()
        if not access_token:
            return None
        headers = {"Authorization": f"Bearer {access_token}"}
    return headers

def get_youtube_playlists():
    creds = get_youtube_credentials()
    yt = build("youtube", "v3", credentials=creds)
    playlists = []
    request = yt.playlists().list(part="snippet", mine=True, maxResults=50)
    while request:
        response = request.execute()
        for pl in response['items']:
            playlists.append({'id': pl['id'], 'title': pl['snippet']['title']})
        request = yt.playlists().list_next(request, response)
    return playlists


# === ROUTES ===
@app.route('/')
def index():
    if 'email' not in session:
        return redirect(url_for('login'))
    return redirect(url_for('home'))


@app.route('/login')
def login():
    flow = Flow.from_client_secrets_file(
        CLIENT_SECRETS_FILE,
        scopes=GOOGLE_SCOPES,
        redirect_uri=url_for('callback', _external=True)
    )
    auth_url, _ = flow.authorization_url(prompt='consent')
    session['auth_flow'] = auth_url
    return redirect(auth_url)


@app.route('/callback')
def callback():
    flow = Flow.from_client_secrets_file(
        CLIENT_SECRETS_FILE,
        scopes=GOOGLE_SCOPES,
        redirect_uri=url_for('callback', _external=True)
    )
    flow.fetch_token(authorization_response=request.url)
    credentials = flow.credentials

    # Store required credentials info in session
    session['google_creds'] = {
        'token': credentials.token,
        'refresh_token': credentials.refresh_token or '',
        'token_uri': credentials.token_uri,
        'client_id': credentials.client_id,
        'client_secret': credentials.client_secret,
        'scopes': credentials.scopes
    }

    print("✅ Saved google_creds:", session['google_creds'])


    # Fetch user info
    oauth2 = build('oauth2', 'v2', credentials=credentials)
    user_info = oauth2.userinfo().get().execute()

    session['email'] = user_info['email']
    session['name'] = user_info['name']
    session['picture'] = user_info.get('picture', '')

    return redirect(url_for('home'))

@app.route('/spotify/login')
def spotify_login():
    scope = "playlist-read-private playlist-read-collaborative user-library-read"
    redirect_uri = os.getenv('SPOTIFY_REDIRECT_URI')

    auth_url = (
        f"{SPOTIFY_AUTH_URL}?response_type=code&show_dialog=true"
        f"&client_id={os.getenv('SPOTIFY_CLIENT_ID')}"
        f"&redirect_uri={urllib.parse.quote(redirect_uri, safe='')}"
        f"&scope={urllib.parse.quote(scope, safe='')}"
    )
    return redirect(auth_url)


@app.route('/spotify/callback')
def spotify_callback():
    code = request.args.get('code')
    redirect_uri = os.getenv('SPOTIFY_REDIRECT_URI')

    token_response = requests.post(
        SPOTIFY_TOKEN_URL,
        data={
            'grant_type': 'authorization_code',
            'code': code,
            'redirect_uri': redirect_uri,
            'client_id': os.getenv('SPOTIFY_CLIENT_ID'),
            'client_secret': os.getenv('SPOTIFY_CLIENT_SECRET'),
        }
    )

    token_data = token_response.json()
    access_token = token_data.get('access_token')
    session['spotify_token'] = access_token

    profile = requests.get(
        f"{SPOTIFY_API_BASE}/me",
        headers={"Authorization": f"Bearer {access_token}"}
    ).json()
    session['spotify_username'] = profile.get('display_name', 'Spotify User')

    return redirect(url_for('home'))




@app.route('/home')
def home():
    if 'email' not in session:
        return redirect(url_for('login'))
    return render_template("home.html", name=session['name'], email=session['email'])


@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('index'))


@app.route('/spotify/playlists')
def spotify_playlists():
    token = session.get('spotify_token')
    if not token:
        return redirect(url_for('spotify_login'))

    # Fetch Spotify playlists
    playlists = []
    headers = {"Authorization": f"Bearer {token}"}
    url = f"{SPOTIFY_API_BASE}/me/playlists"

    while url:
        res = requests.get(url, headers=headers).json()
        for pl in res.get('items', []):
            playlists.append({
                'id': pl['id'],
                'name': pl['name'],
                'total': pl['tracks']['total']
            })
        url = res.get('next')

    # ✅ Fetch YouTube playlists
    try:
        creds = get_youtube_credentials()
        yt = build("youtube", "v3", credentials=creds)
        yt_playlists = []

        nextPageToken = None
        while True:
            response = yt.playlists().list(
                part="snippet",
                mine=True,
                maxResults=50,
                pageToken=nextPageToken
            ).execute()

            for item in response.get("items", []):
                yt_playlists.append({
                    'id': item['id'],
                    'title': item['snippet']['title']
                })

            nextPageToken = response.get("nextPageToken")
            if not nextPageToken:
                break

    except Exception as e:
        print("[YouTube Playlist Fetch Error]", e)
        yt_playlists = []

    # Pass both Spotify and YouTube playlists to template
    return render_template("playlists.html", playlists=playlists, yt_playlists=yt_playlists)

# === LIKED SONGS ===
@app.route('/spotify/liked')
def liked_songs():
    if 'spotify_token' not in session:
        return redirect(url_for('spotify_login'))

    access_token = session['spotify_token']
    headers = { "Authorization": f"Bearer {access_token}" }

    liked_tracks = []
    url = f"{SPOTIFY_API_BASE}/me/tracks?limit=50"
    count = 0
    max_songs = 100

    while url:
        response = requests.get(url, headers=headers)

        if response.status_code == 429:
            retry_after = int(response.headers.get("Retry-After", 5))
            print(f"Rate limited. Retrying after {retry_after} seconds...")
            time.sleep(retry_after)
            continue  # retry same request

        if response.status_code != 200:
            return f"Failed to fetch liked songs: {response.text}", 500

        data = response.json()

        for item in data.get('items', []):
            track = item.get('track')
            if track:
                liked_tracks.append({
                    "name": track.get('name'),
                    "artists": ", ".join(artist['name'] for artist in track.get('artists', [])),
                    "album": track.get('album', {}).get('name', 'Unknown Album')
                })
                count += 1
                if count >= max_songs:
                    url = None
                    break

        url = data.get('next')
        time.sleep(0.3)  # throttle to avoid rate limit

    return render_template("liked.html", liked_tracks=liked_tracks)




from flask import copy_current_request_context, session as flask_session, request
@app.route('/spotify/transfer/<playlist_id>', methods=['GET', 'POST'])
def transfer_playlist(playlist_id):
    if 'spotify_token' not in flask_session:
        return redirect(url_for('spotify_login'))

    headers = get_spotify_headers()
    if headers is None:
        return redirect(url_for('spotify_login'))

    info = requests.get(f"{SPOTIFY_API_BASE}/playlists/{playlist_id}", headers=headers).json()
    default_name = info.get("name") or "Imported Playlist"
    print(f"[Spotify Playlist Name]: {default_name}", flush=True)

    # === Handle form inputs ===
    selected_existing_id = request.form.get("existing_yt_playlist") or None
    custom_name = request.form.get("new_playlist_name") or default_name

    # Store in session (for access inside thread)
    flask_session['selected_existing_yt_id'] = selected_existing_id
    flask_session['custom_yt_name'] = custom_name

    # === Fetch tracks ===
    tracks = []
    next_url = f"{SPOTIFY_API_BASE}/playlists/{playlist_id}/tracks?limit=100"
    while next_url:
        response = requests.get(next_url, headers=headers)

        if response.status_code == 429:
            retry_after = int(response.headers.get("Retry-After", 5))
            time.sleep(retry_after)
            continue

        if response.status_code != 200:
            return f"Failed to fetch playlist tracks: {response.text}", 500

        data = response.json()
        for item in data.get('items', []):
            t = item.get('track')
            if t:
                q = f"{t['name']} {t['artists'][0]['name']} audio"
                tracks.append(q)

        next_url = data.get('next')
        time.sleep(0.2)

    user_key = flask_session.get('email')
    transfer_state[user_key] = {
        'total': len(tracks),
        'done': 0,
        'current_track': '',
        'start_time': time.time(),
        'errors': [],
        'status': 'in_progress',
        'yt_playlist_id': None
    }

    google_creds_dict = flask_session.get('google_creds')
    if not google_creds_dict or 'token' not in google_creds_dict:
        transfer_state[user_key]['status'] = 'error'
        transfer_state[user_key]['errors'].append({
            'track': 'Playlist',
            'error': 'Missing or invalid Google credentials. Please re-login.'
        })
        return render_template("transfer_progress.html")

    google_creds_copy = dict(google_creds_dict)

    @copy_current_request_context
    def transfer():
        try:
            creds = Credentials(**google_creds_copy)
            yt = build("youtube", "v3", credentials=creds)

            # === Use existing or create new YouTube playlist ===
            existing_yt_id = flask_session.get('selected_existing_yt_id')
            yt_id = None

            if existing_yt_id:
                yt_id = existing_yt_id
                print(f"[Using existing YouTube playlist]: {yt_id}", flush=True)
            else:
                yt_pl = yt.playlists().insert(
                    part="snippet,status",
                    body={
                        "snippet": {"title": flask_session.get('custom_yt_name'), "description": "Imported from Spotify"},
                        "status": {"privacyStatus": "private"}
                    }
                ).execute()
                yt_id = yt_pl['id']
                print(f"[Created new YouTube playlist]: {yt_id}", flush=True)

            transfer_state[user_key]['yt_playlist_id'] = yt_id

            for i, q in enumerate(tracks):
                if transfer_state[user_key]['status'] == 'cancelled':
                    break

                transfer_state[user_key]['current_track'] = q
                try:
                    search = yt.search().list(q=q, part="snippet", maxResults=1, type="video").execute()
                    if search.get('items'):
                        vid = search['items'][0]['id']['videoId']
                        yt.playlistItems().insert(
                            part="snippet",
                            body={"snippet": {
                                "playlistId": yt_id,
                                "resourceId": {"kind": "youtube#video", "videoId": vid}
                            }}
                        ).execute()
                    else:
                        raise Exception("No YouTube result")
                except Exception as e:
                    transfer_state[user_key]['errors'].append({'track': q, 'error': str(e)})

                transfer_state[user_key]['done'] += 1
                time.sleep(0.4)

            if transfer_state[user_key]['status'] != 'cancelled':
                transfer_state[user_key]['status'] = 'done'

        except Exception as e:
            transfer_state[user_key]['status'] = 'error'
            transfer_state[user_key]['errors'].append({'track': 'Thread', 'error': str(e)})

    threading.Thread(target=transfer).start()
    return render_template("transfer_progress.html")

@app.route('/transfer/progress')
def transfer_progress():
    user_key = session.get('email')
    progress = transfer_state.get(user_key)
    if not progress:
        return jsonify({'error': 'No transfer in progress'}), 404

    elapsed = time.time() - progress['start_time']
    done = progress['done']
    total = progress['total']
    speed = done / elapsed if elapsed else 0
    eta = (total - done) / speed if speed > 0 else -1

    return jsonify({
        'done': done,
        'total': total,
        'speed': f"{speed:.2f} tracks/sec",
        'eta': f"{int(eta)} sec" if eta > 0 else "Estimating...",
        'current_track': progress.get('current_track'),
        'status': progress.get('status'),
        'errors': progress.get('errors'),
        'youtube_url': f"https://youtube.com/playlist?list={progress.get('yt_playlist_id')}" if progress.get('yt_playlist_id') else None
    })


@app.route('/transfer/cancel', methods=['POST'])
def cancel_transfer():
    user_key = session.get('email')
    if user_key in transfer_state:
        transfer_state[user_key]['status'] = 'cancelled'
    return jsonify({'status': 'cancelled'})


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=3000)
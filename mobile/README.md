# Wilo mobile

A Flutter client for Wilo inside Open WebUI.

## Run locally

```sh
flutter pub get
flutter run --dart-define=WILO_BASE_URL=https://ai.wilopocargo.com
```

The app uses the existing Open WebUI email/password session endpoint. It stores only the returned bearer token in platform secure storage.

## Current scope

- Sign in and sign out
- Wilo availability and first-start gate
- Hari ini, Chat, and Aktivitas tabs
- Real Wilo chat history and streamed replies
- Follow-up add, complete, and remove actions
- Dark Material 3 theme with neutral black and gray surfaces

Threads, calls, connector OAuth, push notifications, and leader-only activity details remain on the next slices. The app never invents permissions or work status. The server response controls what it shows.

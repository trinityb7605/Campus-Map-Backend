# Campus-Map-Backend

CS Project 1 - Interactive Campus Map backend.

## API

The service returns the JSON datasets from these endpoints:

- `GET /buildings`
- `GET /parking`
- `GET /services`
- `GET /departments`

Authenticated profile endpoints:

- `GET /profile` returns the current user's `username`, `email`,
  `schedulesCount`, and `favoritesCount`.
- `PATCH /profile` accepts `{"username": "new-name"}` and returns the updated
  `username` and `email`. Usernames must be 3-20 characters and unique without
  regard to capitalization.

Authenticated class schedule endpoints:

- `GET /schedule` lists the current user's classes, ordered by weekday and start
  time.
- `POST /schedule` creates a class.
- `PUT /schedule/{class_id}` updates one of the current user's classes.
- `DELETE /schedule/{class_id}` removes one of the current user's classes.

Class requests use `title`, `day`, `start_time`, `end_time`, `buildingId`,
`room`, and optional `notes`. Times use 24-hour `HH:MM` format and weekdays
use their full English names, including `Thursday`.

When deploying on Render, set the service root directory to
`backend/render_git/Campus-Map-Backend` and use the included `render.yaml`.
The frontend uses `https://mobile-courses-api.onrender.com` by default. Set
`EXPO_PUBLIC_API_URL` in the frontend environment to the service's public base
URL if the deployed Render URL differs.

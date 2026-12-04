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

Authenticated schedule endpoints:

- `GET /schedules` lists the current user's named schedule folders and class
  counts.
- `POST /schedules` creates a folder with `{"name": "Fall 2026"}`.
- `GET /schedules/current` returns the selected schedule and its classes, or
  `null` if none is selected.
- `GET /schedules/{schedule_id}` returns one folder and its classes.
- `PATCH /schedules/{schedule_id}` renames a folder.
- `DELETE /schedules/{schedule_id}` deletes the folder and its classes. If it
  was current, no schedule remains selected.
- `PUT /schedules/{schedule_id}/current` selects the current schedule.
- `GET /schedule` lists classes in the current schedule.
- `POST /schedule`, `PUT /schedule/{class_id}`, and
  `DELETE /schedule/{class_id}` manage classes in the current schedule.
- `POST /schedules/{schedule_id}/classes`,
  `PUT /schedules/{schedule_id}/classes/{class_id}`, and
  `DELETE /schedules/{schedule_id}/classes/{class_id}` manage classes in a
  specific folder.

Class requests use `title`, `day`, `start_time`, `end_time`, `buildingId`,
`room`, and optional `notes`. Times use 24-hour `HH:MM` format and weekdays
use their full English names, including `Thursday`. Existing classes are
migrated into a current `My Schedule` folder when the user next accesses
schedules.

When deploying on Render, set the service root directory to
`backend/render_git/Campus-Map-Backend` and use the included `render.yaml`.
The frontend uses `https://mobile-courses-api.onrender.com` by default. Set
`EXPO_PUBLIC_API_URL` in the frontend environment to the service's public base
URL if the deployed Render URL differs.

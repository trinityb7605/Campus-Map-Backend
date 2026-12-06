import logging
from datetime import datetime, timezone
from typing import Annotated, Literal
from fastapi import Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import OAuth2PasswordRequestForm
from fastapi.responses import JSONResponse
from pymongo import ReturnDocument
from pymongo.collection import Collection
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError, PyMongoError
from mainmongo import DatabaseConfigurationError, get_database, CASE_INSENSITIVE, DatabaseConfigurationError, get_database
from schema import Building, BuildingCreate, BuildingDetails, CampusUnit, ParkingLot, ParkingLotCreate, ChatRequest, ChatResponse, Token, UserCreate, UserPublic, UserProfileUpdate, ProfileSummary, FavoritePlace, FavoriteRef, ScheduleClass, ScheduleClassInput, ScheduleNameInput, ScheduleSummary, ScheduleDetails, ScheduleRef, ScheduleClassRef
from rag_service import ChatUnavailableError, answer_question
from auth import AuthConfigurationError, CurrentUser, UsersCollection, create_access_token, get_current_user, hash_password, verify_password
from bson import ObjectId
from bson.errors import InvalidId
from social import router as social_router


logger = logging.getLogger(__name__)

# create FastAPI app that holds backend routes
app = FastAPI()

# allow browser apps to call API during development
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# chat connections, user search, location sharing (see social.py)
app.include_router(social_router)

# return service error when database settings missing
@app.exception_handler(DatabaseConfigurationError)
async def database_configuration_error(
    _request: Request, exc: DatabaseConfigurationError
) -> JSONResponse:
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content={"detail": str(exc)},
    )

# return service error when SECRET_KEY is missing
@app.exception_handler(AuthConfigurationError)
async def auth_configuration_error(
    _request: Request, exc: AuthConfigurationError
) -> JSONResponse:
    logger.error("Auth is not configured: %s", exc)
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content={"detail": "Authentication is temporarily unavailable."},
    )

# log database failures & return safe error to caller
@app.exception_handler(PyMongoError)
async def database_operation_error(
    _request: Request, exc: PyMongoError
) -> JSONResponse:
    logger.error("MongoDB operation failed (%s)", type(exc).__name__)
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content={"detail": "The database is temporarily unavailable."},
    )

# return service error when chat provider can't answer
@app.exception_handler(ChatUnavailableError)
async def chat_unavailable_error(
    _request: Request, exc: ChatUnavailableError
) -> JSONResponse:
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content={"detail": str(exc)},
    )

# get buildings collection for route that needs it
def get_buildings_collection(
    database: Annotated[Database, Depends(get_database)],
) -> Collection:
    return database["buildings"]

# get parking lots collection for route that needs it
def get_parking_collection(
    database: Annotated[Database, Depends(get_database)],
) -> Collection:
    return database["parkinglots"]

# get services collection for route that needs it
def get_services_collection(
    database: Annotated[Database, Depends(get_database)],
) -> Collection:
    return database["university_services"]

# get departments collection for route that needs it
def get_departments_collection(
    database: Annotated[Database, Depends(get_database)],
) -> Collection:
    return database["departments"]

# let FastAPI inject right collection into each route
BuildingsCollection = Annotated[Collection, Depends(get_buildings_collection)]
ParkingCollection = Annotated[Collection, Depends(get_parking_collection)]
ServicesCollection = Annotated[Collection, Depends(get_services_collection)]
DepartmentsCollection = Annotated[Collection, Depends(get_departments_collection)]

# rename database fields to match API's campus unit response
def to_unit(document: dict) -> dict:
    # shape university_services/departments doc for API
    return {
        "id": document["_id"],
        "name": document["name"],
        "category": document.get("category"),
        "buildingId": document.get("buildingId"),
        "room": document.get("room"),
        "description": document.get("description"),
        "phone": document.get("phone"),
        "email": document.get("email"),
        "hours": document.get("hours"),
        "hours_note": document.get("hours_note"),
        "webpage": document.get("official_website"),
        "catalog_webpage": document.get("catalog_website"),
    }

# format campus units & sort by name
def to_units(documents) -> list[dict]:
    return [
        to_unit(document)
        for document in sorted(documents, key=lambda d: d["name"].casefold())
    ]

# create account: validate, make sure email/username are free, hash password, save
@app.post("/signup", response_model=UserPublic, status_code=status.HTTP_201_CREATED)
def signup(user: UserCreate, users: UsersCollection) -> dict:
    # one query checks both fields (case-insensitive)
    existing = users.find_one(
        {"$or": [{"email": user.email}, {"username": user.username}]},
        collation=CASE_INSENSITIVE,
    )
    if existing is not None:
        detail = (
            "An account with that email already exists."
            if existing["email"] == user.email
            else "That username is already taken."
        )
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)

    document = {
        "username": user.username,
        "email": user.email,
        "hashed_password": hash_password(user.password),
        "created_at": datetime.now(timezone.utc),
    }
    try:
        users.insert_one(document)
    except DuplicateKeyError:
        # someone else signed up with the same email/username a split second ago
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="That email or username is already taken.",
        )
    return document

# log in: Swagger/OAuth2 form sends the EMAIL in the field called "username"
@app.post("/login", response_model=Token)
def login(
    form_data: Annotated[OAuth2PasswordRequestForm, Depends()],
    users: UsersCollection,
) -> dict:
    identifier = form_data.username.strip()
    user = users.find_one({"$or": [{"email": identifier.lower()}, {"username": identifier}]}, collation=CASE_INSENSITIVE)
    # same message for "no such user" & "wrong password" so attackers can't tell which
    if user is None or not verify_password(form_data.password, user["hashed_password"]):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return {"access_token": create_access_token(user["email"], str(user["_id"])), "token_type": "bearer"}

# return the logged-in user's info (the app can call this on startup to check the token)
@app.get("/protected", response_model=UserPublic)
def me(current_user: CurrentUser) -> dict:
    return current_user

# return the current user's profile details and saved-item counts
@app.get("/profile", response_model=ProfileSummary)
def get_profile(
    current_user: CurrentUser,
    database: Annotated[Database, Depends(get_database)],
) -> dict:
    user_id = current_user["_id"]
    schedules = database["schedules"]
    classes = database["class_schedules"]
    users = database["users"]
    migrate_legacy_classes(current_user, schedules, classes, users)
    return {
        "id": str(current_user["_id"]),
        "username": current_user["username"],
        "email": current_user["email"],
        "schedulesCount": schedules.count_documents({"user_id": user_id}),
        "favoritesCount": database["favorites"].count_documents({"user_id": user_id}),
    }

# update the current user's profile username
@app.patch("/profile", response_model=UserPublic)
def update_profile(
    body: UserProfileUpdate,
    current_user: CurrentUser,
    users: UsersCollection,
) -> dict:
    existing = users.find_one(
        {"username": body.username, "_id": {"$ne": current_user["_id"]}},
        {"_id": 1},
        collation=CASE_INSENSITIVE,
    )
    if existing is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="That username is already taken.",
        )

    try:
        users.update_one(
            {"_id": current_user["_id"]},
            {"$set": {"username": body.username}},
        )
    except DuplicateKeyError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="That username is already taken.",
        )

    return {"id": str(current_user["_id"]), "username": body.username, "email": current_user["email"]}

# return all buildings from MongoDB
@app.get("/buildings", response_model=list[Building])
def get_buildings(collection: BuildingsCollection) -> list[dict]:
    return list(collection.find())

# validate & save new building
@app.post(
    "/buildings",
    response_model=Building,
    status_code=status.HTTP_201_CREATED,
)
def create_building(
    building: BuildingCreate,
    collection: BuildingsCollection,
) -> dict:
    # convert Pydantic model into MongoDB document
    document = building.model_dump()
    collection.insert_one(document)
    return document

# find 1 building by campus ID
@app.get("/buildings/{building_id}", response_model=Building)
def get_building(
    building_id: int,
    collection: BuildingsCollection,
) -> dict:
    building = collection.find_one({"buildingId": building_id})
    if building is None:
        raise HTTPException(status_code=404, detail="Building not found")
    return building


# return building with services & departments
@app.get("/buildings/{building_id}/details", response_model=BuildingDetails)
def get_building_details(
    building_id: int,
    buildings: BuildingsCollection,
    services: ServicesCollection,
    departments: DepartmentsCollection,
) -> dict:
    # find building first (missing ID returns 404)
    building = buildings.find_one({"buildingId": building_id})
    if building is None:
        raise HTTPException(status_code=404, detail="Building not found")

    # use same building ID to find related services & departments
    query = {"buildingId": building_id}
    return {
        "building": {
            "id": building["buildingId"],
            "name": building["name"],
            "category": building["category"],
            "coordinates": building["coordinates"],
            "description": building.get("demo_description"),
            "images": building.get("images", []),
        },
        "services": to_units(services.find(query)),
        "departments": to_units(departments.find(query)),
    }

# return all parking lots from MongoDB
@app.get("/parking", response_model=list[ParkingLot])
def get_parking(collection: ParkingCollection) -> list[dict]:
    return list(collection.find())

# validate & save new parking lot
@app.post(
    "/parking",
    response_model=ParkingLot,
    status_code=status.HTTP_201_CREATED,
)
def create_parking_lot(
    parking_lot: ParkingLotCreate,
    collection: ParkingCollection,
) -> dict:
    document = parking_lot.model_dump()
    collection.insert_one(document)
    return document

# find 1 parking lot by lot ID
@app.get("/parking/{lot_id}", response_model=ParkingLot)
def get_parking_lot(
    lot_id: int,
    collection: ParkingCollection,
) -> dict:
    parking_lot = collection.find_one({"lotId": lot_id})
    if parking_lot is None:
        raise HTTPException(status_code=404, detail="Parking lot not found")
    return parking_lot

# return all services using API response shape
@app.get("/services", response_model=list[CampusUnit])
def get_services(collection: ServicesCollection) -> list[dict]:
    return [to_unit(document) for document in collection.find()]

# find 1 service by MongoDB ID
@app.get("/services/{service_id}", response_model=CampusUnit)
def get_service(service_id: str, collection: ServicesCollection) -> dict:
    service = collection.find_one({"_id": service_id})
    if service is None:
        raise HTTPException(status_code=404, detail="Service not found")
    return to_unit(service)

# return all departments using API response shape
@app.get("/departments", response_model=list[CampusUnit])
def get_departments(collection: DepartmentsCollection) -> list[dict]:
    return [to_unit(document) for document in collection.find()]

# find 1 department by MongoDB ID
@app.get("/departments/{department_id}", response_model=CampusUnit)
def get_department(department_id: str, collection: DepartmentsCollection) -> dict:
    department = collection.find_one({"_id": department_id})
    if department is None:
        raise HTTPException(status_code=404, detail="Department not found")
    return to_unit(department)

# return buildings whose names contain search text
@app.get("/search", response_model=list[Building])
def search_buildings(
    collection: BuildingsCollection,
    q: Annotated[str, Query()] = "",
) -> list[dict]:
    # compare case-insensitively (capitalization doesn't matter)
    query = q.casefold()
    return [
        building
        for building in collection.find()
        if query in building["name"].casefold()
    ]


# --- AI Chat ---
# answer chat question using campus records & RAG service
@app.post("/chat", response_model=ChatResponse)
def chat(
    request: ChatRequest,
    database: Annotated[Database, Depends(get_database)],
) -> dict:
    # pass earlier turns so short follow-up questions have context
    return answer_question(
        database,
        request.message,
        [m.model_dump() for m in request.history],
        logging.basicConfig(level=logging.INFO)
    )

# tell caller when new record uses ID that already exists
@app.exception_handler(DuplicateKeyError)
async def duplicate_key_error(
    _request: Request, _exc: DuplicateKeyError
) -> JSONResponse:
    return JSONResponse(
        status_code=status.HTTP_409_CONFLICT,
        content={"detail": "A record with that ID already exists."},
    )


# --- Favorite Locations ---
# fetch favorites collection
def get_favorites_collection(
    database: Annotated[Database, Depends(get_database)],
) -> Collection:
    return database["favorites"]
FavoritesCollection = Annotated[Collection, Depends(get_favorites_collection)]

# list current user's favorites (new->old) with location details
@app.get("/favorites", response_model=list[FavoritePlace])
def get_favorites(
    current_user: CurrentUser,
    favorites: FavoritesCollection,
    buildings: BuildingsCollection,
    parking: ParkingCollection,
) -> list[dict]:
    docs = list(favorites.find({"user_id": current_user["_id"]}).sort("created_at", -1))
    building_ids = [d["place_id"] for d in docs if d["kind"] == "building"]
    lot_ids = [d["place_id"] for d in docs if d["kind"] == "parking"]
    building_by_id = {b["buildingId"]: b for b in buildings.find({"buildingId": {"$in": building_ids}})}
    lot_by_id = {p["lotId"]: p for p in parking.find({"lotId": {"$in": lot_ids}})}

    result = []
    for d in docs:
        source = (building_by_id if d["kind"] == "building" else lot_by_id).get(d["place_id"])
        if source is None:
            continue    # place was deleted from campus data/else
        result.append({"kind": d["kind"], "id": d["place_id"], "name": source["name"], "category": source["category"], "coordinates": source["coordinates"]})
    return result

# add location to favorites (save)
@app.put("/favorites/{kind}/{place_id}", response_model=FavoriteRef)
def add_favorite(
    kind: Literal["building", "parking"],
    place_id: int,
    current_user: CurrentUser,
    favorites: FavoritesCollection,
    buildings: BuildingsCollection,
    parking: ParkingCollection,
) -> dict:
    exists = (
        buildings.find_one({"buildingId": place_id}, {"_id": 1})
        if kind == "building"
        else parking.find_one({"lotId": place_id}, {"_id": 1})
    )
    if exists is None:
        raise HTTPException(status_code=404, detail="Place not found")
    favorites.update_one(
        {"user_id": current_user["_id"], "kind": kind, "place_id": place_id},
        {"$setOnInsert": {"created_at": datetime.now(timezone.utc)}},
        upsert=True    # doesn't trigger DuplicateKeyError
    )
    return {"kind": kind, "id": place_id}

# remove favorited location (delete)
@app.delete("/favorites/{kind}/{place_id}", response_model=FavoriteRef)
def remove_favorite(
    kind: Literal["building", "parking"],
    place_id: int,
    current_user: CurrentUser,
    favorites: FavoritesCollection,
) -> dict:
    favorites.delete_one({"user_id": current_user["_id"], "kind": kind, "place_id": place_id})
    return {"kind": kind, "id": place_id}


# --- Named Class Schedules ---
WEEKDAY_ORDER = {
    day: index
    for index, day in enumerate(
        ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
    )
}


def get_schedule_collection(
    database: Annotated[Database, Depends(get_database)],
) -> Collection:
    return database["class_schedules"]


def get_schedule_folders_collection(
    database: Annotated[Database, Depends(get_database)],
) -> Collection:
    return database["schedules"]

# let FastAPI inject right collection into each route
ScheduleFoldersCollection = Annotated[Collection, Depends(get_schedule_folders_collection)]
ScheduleCollection = Annotated[Collection, Depends(get_schedule_collection)]

def parse_schedule_id(schedule_id: str) -> ObjectId:
    try:
        return ObjectId(schedule_id)
    except InvalidId:
        raise HTTPException(status_code=404, detail="Schedule not found")


def parse_class_id(class_id: str) -> ObjectId:
    try:
        return ObjectId(class_id)
    except InvalidId:
        raise HTTPException(status_code=404, detail="Class not found")


def migrate_legacy_classes(
    current_user: dict,
    schedules: Collection,
    classes: Collection,
    users: Collection,
) -> None:
    user_id = current_user["_id"]
    legacy_filter = {"user_id": user_id, "schedule_id": {"$exists": False}}
    if classes.find_one(legacy_filter, {"_id": 1}) is None:
        return

    name_key = "my schedule"
    folder = schedules.find_one({"user_id": user_id, "name_key": name_key})
    if folder is None:
        document = {
            "user_id": user_id,
            "name": "My Schedule",
            "name_key": name_key,
            "created_at": datetime.now(timezone.utc),
        }
        try:
            result = schedules.insert_one(document)
            schedule_id = result.inserted_id
        except DuplicateKeyError:
            folder = schedules.find_one({"user_id": user_id, "name_key": name_key})
            if folder is None:
                raise
            schedule_id = folder["_id"]
    else:
        schedule_id = folder["_id"]

    users.update_one(
        {
            "_id": user_id,
            "$or": [
                {"current_schedule_id": {"$exists": False}},
                {"current_schedule_id": None},
            ],
        },
        {"$set": {"current_schedule_id": schedule_id}},
    )
    classes.update_many(legacy_filter, {"$set": {"schedule_id": schedule_id}})


def current_schedule_id(current_user: dict, users: Collection) -> ObjectId | None:
    user = users.find_one({"_id": current_user["_id"]}, {"current_schedule_id": 1})
    selected_id = user.get("current_schedule_id") if user else None
    if selected_id is None:
        return None
    current_user["current_schedule_id"] = selected_id
    return selected_id


def find_current_schedule(
    current_user: dict,
    schedules: Collection,
    users: Collection,
) -> dict | None:
    selected_id = current_schedule_id(current_user, users)
    if selected_id is None:
        return None

    folder = schedules.find_one(
        {"_id": selected_id, "user_id": current_user["_id"]}
    )
    if folder is None:
        users.update_one(
            {"_id": current_user["_id"], "current_schedule_id": selected_id},
            {"$unset": {"current_schedule_id": ""}},
        )
        current_user.pop("current_schedule_id", None)
    return folder


def find_owned_schedule(
    schedule_id: str,
    current_user: dict,
    schedules: Collection,
) -> dict:
    folder = schedules.find_one(
        {
            "_id": parse_schedule_id(schedule_id),
            "user_id": current_user["_id"],
        }
    )
    if folder is None:
        raise HTTPException(status_code=404, detail="Schedule not found")
    return folder

def canonical_schedule_day(day: str) -> str:
    return "Thursday" if day == "Thrusday" else day

def to_schedule_class(document: dict, building_names: dict[int, str]) -> dict:
    return {
        "id": str(document["_id"]),
        "title": document["title"],
        "day": canonical_schedule_day(document["day"]),
        "start_time": document["start_time"],
        "end_time": document["end_time"],
        "buildingId": document["buildingId"],
        "buildingName": building_names.get(document["buildingId"]),
        "room": document["room"],
        "notes": document.get("notes", ""),
    }

def building_name_map(buildings: Collection, ids: set[int]) -> dict[int, str]:
    found = buildings.find(
        {"buildingId": {"$in": list(ids)}},
        {"_id": 0, "buildingId": 1, "name": 1},
    )
    return {building["buildingId"]: building["name"] for building in found}


def require_building(buildings: Collection, building_id: int) -> None:
    if buildings.find_one({"buildingId": building_id}, {"_id": 1}) is None:
        raise HTTPException(status_code=422, detail="Building does not exist.")


def schedule_classes(
    folder: dict,
    current_user: dict,
    classes: Collection,
    buildings: Collection,
) -> list[dict]:
    documents = list(
        classes.find(
            {"user_id": current_user["_id"], "schedule_id": folder["_id"]}
        )
    )
    documents.sort(
        key=lambda document: (
            WEEKDAY_ORDER[canonical_schedule_day(document["day"])],
            document["start_time"],
        )
    )
    names = building_name_map(
        buildings, {document["buildingId"] for document in documents}
    )
    return [to_schedule_class(document, names) for document in documents]


def to_schedule_summary(
    folder: dict,
    selected_id: ObjectId | None,
    class_count: int,
) -> dict:
    return {
        "id": str(folder["_id"]),
        "name": folder["name"],
        "isCurrent": folder["_id"] == selected_id,
        "classCount": class_count,
    }


def to_schedule_details(
    folder: dict,
    current_user: dict,
    selected_id: ObjectId | None,
    classes: Collection,
    buildings: Collection,
) -> dict:
    class_list = schedule_classes(folder, current_user, classes, buildings)
    return {
        **to_schedule_summary(folder, selected_id, len(class_list)),
        "classes": class_list,
    }


def create_class(
    body: ScheduleClassInput,
    folder: dict,
    current_user: dict,
    classes: Collection,
    buildings: Collection,
) -> dict:
    require_building(buildings, body.buildingId)
    document = {
        **body.model_dump(),
        "user_id": current_user["_id"],
        "schedule_id": folder["_id"],
        "created_at": datetime.now(timezone.utc),
    }
    classes.insert_one(document)
    names = building_name_map(buildings, {body.buildingId})
    return to_schedule_class(document, names)


def update_class(
    class_id: str,
    body: ScheduleClassInput,
    folder: dict,
    current_user: dict,
    classes: Collection,
    buildings: Collection,
) -> dict:
    require_building(buildings, body.buildingId)
    updated = classes.find_one_and_update(
        {
            "_id": parse_class_id(class_id),
            "user_id": current_user["_id"],
            "schedule_id": folder["_id"],
        },
        {"$set": body.model_dump()},
        return_document=ReturnDocument.AFTER,
    )
    if updated is None:
        raise HTTPException(status_code=404, detail="Class not found")
    names = building_name_map(buildings, {body.buildingId})
    return to_schedule_class(updated, names)


def remove_class(
    class_id: str,
    folder: dict,
    current_user: dict,
    classes: Collection,
) -> dict:
    result = classes.delete_one(
        {
            "_id": parse_class_id(class_id),
            "user_id": current_user["_id"],
            "schedule_id": folder["_id"],
        }
    )
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Class not found")
    return {"id": class_id}


def schedule_created_at(folder: dict) -> datetime:
    created_at = folder.get("created_at")
    if created_at is None:
        return datetime.min.replace(tzinfo=timezone.utc)
    if created_at.tzinfo is None:
        return created_at.replace(tzinfo=timezone.utc)
    return created_at


@app.get("/schedules", response_model=list[ScheduleSummary])
def list_schedules(
    current_user: CurrentUser,
    schedules: ScheduleFoldersCollection,
    classes: ScheduleCollection,
    users: UsersCollection,
) -> list[dict]:
    migrate_legacy_classes(current_user, schedules, classes, users)
    selected_id = current_schedule_id(current_user, users)
    folders = list(schedules.find({"user_id": current_user["_id"]}))
    folders.sort(key=schedule_created_at)
    return [
        to_schedule_summary(
            folder,
            selected_id,
            classes.count_documents(
                {"user_id": current_user["_id"], "schedule_id": folder["_id"]}
            ),
        )
        for folder in folders
    ]


@app.get("/schedules/current", response_model=ScheduleDetails | None)
def get_current_schedule(
    current_user: CurrentUser,
    schedules: ScheduleFoldersCollection,
    classes: ScheduleCollection,
    buildings: BuildingsCollection,
    users: UsersCollection,
) -> dict | None:
    migrate_legacy_classes(current_user, schedules, classes, users)
    folder = find_current_schedule(current_user, schedules, users)
    if folder is None:
        return None
    selected_id = folder["_id"]
    return to_schedule_details(
        folder, current_user, selected_id, classes, buildings
    )


@app.get("/schedules/{schedule_id}", response_model=ScheduleDetails)
def get_schedule_by_id(
    schedule_id: str,
    current_user: CurrentUser,
    schedules: ScheduleFoldersCollection,
    classes: ScheduleCollection,
    buildings: BuildingsCollection,
    users: UsersCollection,
) -> dict:
    migrate_legacy_classes(current_user, schedules, classes, users)
    folder = find_owned_schedule(schedule_id, current_user, schedules)
    selected_id = current_schedule_id(current_user, users)
    return to_schedule_details(
        folder, current_user, selected_id, classes, buildings
    )


@app.post(
    "/schedules",
    response_model=ScheduleSummary,
    status_code=status.HTTP_201_CREATED,
)
def create_schedule(
    body: ScheduleNameInput,
    current_user: CurrentUser,
    schedules: ScheduleFoldersCollection,
    classes: ScheduleCollection,
    users: UsersCollection,
) -> dict:
    migrate_legacy_classes(current_user, schedules, classes, users)
    name_key = body.name.casefold()
    if schedules.find_one(
        {"user_id": current_user["_id"], "name_key": name_key},
        {"_id": 1},
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A schedule with that name already exists.",
        )

    document = {
        "user_id": current_user["_id"],
        "name": body.name,
        "name_key": name_key,
        "created_at": datetime.now(timezone.utc),
    }
    try:
        result = schedules.insert_one(document)
    except DuplicateKeyError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A schedule with that name already exists.",
        )
    document["_id"] = result.inserted_id

    if current_schedule_id(current_user, users) is None:
        users.update_one(
            {
                "_id": current_user["_id"],
                "$or": [
                    {"current_schedule_id": {"$exists": False}},
                    {"current_schedule_id": None},
                ],
            },
            {"$set": {"current_schedule_id": document["_id"]}},
        )
    selected_id = current_schedule_id(current_user, users)
    return to_schedule_summary(document, selected_id, 0)


@app.patch("/schedules/{schedule_id}", response_model=ScheduleSummary)
def rename_schedule(
    schedule_id: str,
    body: ScheduleNameInput,
    current_user: CurrentUser,
    schedules: ScheduleFoldersCollection,
    classes: ScheduleCollection,
    users: UsersCollection,
) -> dict:
    migrate_legacy_classes(current_user, schedules, classes, users)
    folder = find_owned_schedule(schedule_id, current_user, schedules)
    name_key = body.name.casefold()
    existing = schedules.find_one(
        {
            "user_id": current_user["_id"],
            "name_key": name_key,
            "_id": {"$ne": folder["_id"]},
        },
        {"_id": 1},
    )
    if existing is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A schedule with that name already exists.",
        )
    try:
        schedules.update_one(
            {"_id": folder["_id"], "user_id": current_user["_id"]},
            {"$set": {"name": body.name, "name_key": name_key}},
        )
    except DuplicateKeyError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A schedule with that name already exists.",
        )

    folder["name"] = body.name
    selected_id = current_schedule_id(current_user, users)
    class_count = classes.count_documents(
        {"user_id": current_user["_id"], "schedule_id": folder["_id"]}
    )
    return to_schedule_summary(folder, selected_id, class_count)


@app.delete("/schedules/{schedule_id}", response_model=ScheduleRef)
def delete_schedule(
    schedule_id: str,
    current_user: CurrentUser,
    schedules: ScheduleFoldersCollection,
    classes: ScheduleCollection,
    users: UsersCollection,
) -> dict:
    migrate_legacy_classes(current_user, schedules, classes, users)
    folder = find_owned_schedule(schedule_id, current_user, schedules)
    classes.delete_many(
        {"user_id": current_user["_id"], "schedule_id": folder["_id"]}
    )
    result = schedules.delete_one(
        {"_id": folder["_id"], "user_id": current_user["_id"]}
    )
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Schedule not found")
    users.update_one(
        {"_id": current_user["_id"], "current_schedule_id": folder["_id"]},
        {"$unset": {"current_schedule_id": ""}},
    )
    return {"id": schedule_id}


@app.put("/schedules/{schedule_id}/current", response_model=ScheduleSummary)
def set_current_schedule(
    schedule_id: str,
    current_user: CurrentUser,
    schedules: ScheduleFoldersCollection,
    classes: ScheduleCollection,
    users: UsersCollection,
) -> dict:
    migrate_legacy_classes(current_user, schedules, classes, users)
    folder = find_owned_schedule(schedule_id, current_user, schedules)
    users.update_one(
        {"_id": current_user["_id"]},
        {"$set": {"current_schedule_id": folder["_id"]}},
    )
    class_count = classes.count_documents(
        {"user_id": current_user["_id"], "schedule_id": folder["_id"]}
    )
    return to_schedule_summary(folder, folder["_id"], class_count)


@app.get("/schedule", response_model=list[ScheduleClass])
def get_schedule(
    current_user: CurrentUser,
    schedules: ScheduleFoldersCollection,
    classes: ScheduleCollection,
    buildings: BuildingsCollection,
    users: UsersCollection,
) -> list[dict]:
    migrate_legacy_classes(current_user, schedules, classes, users)
    folder = find_current_schedule(current_user, schedules, users)
    if folder is None:
        return []
    return schedule_classes(folder, current_user, classes, buildings)


@app.post("/schedule", response_model=ScheduleClass, status_code=status.HTTP_201_CREATED)
def add_class(
    body: ScheduleClassInput,
    current_user: CurrentUser,
    schedules: ScheduleFoldersCollection,
    classes: ScheduleCollection,
    buildings: BuildingsCollection,
    users: UsersCollection,
) -> dict:
    migrate_legacy_classes(current_user, schedules, classes, users)
    folder = find_current_schedule(current_user, schedules, users)
    if folder is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Select a current schedule before adding classes.",
        )
    return create_class(body, folder, current_user, classes, buildings)


@app.post(
    "/schedules/{schedule_id}/classes",
    response_model=ScheduleClass,
    status_code=status.HTTP_201_CREATED,
)
def add_class_to_schedule(
    schedule_id: str,
    body: ScheduleClassInput,
    current_user: CurrentUser,
    schedules: ScheduleFoldersCollection,
    classes: ScheduleCollection,
    buildings: BuildingsCollection,
    users: UsersCollection,
) -> dict:
    migrate_legacy_classes(current_user, schedules, classes, users)
    folder = find_owned_schedule(schedule_id, current_user, schedules)
    return create_class(body, folder, current_user, classes, buildings)


@app.put("/schedule/{class_id}", response_model=ScheduleClass)
def edit_class(
    class_id: str,
    body: ScheduleClassInput,
    current_user: CurrentUser,
    schedules: ScheduleFoldersCollection,
    classes: ScheduleCollection,
    buildings: BuildingsCollection,
    users: UsersCollection,
) -> dict:
    migrate_legacy_classes(current_user, schedules, classes, users)
    folder = find_current_schedule(current_user, schedules, users)
    if folder is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Select a current schedule before editing classes.",
        )
    return update_class(class_id, body, folder, current_user, classes, buildings)


@app.put(
    "/schedules/{schedule_id}/classes/{class_id}",
    response_model=ScheduleClass,
)
def edit_class_in_schedule(
    schedule_id: str,
    class_id: str,
    body: ScheduleClassInput,
    current_user: CurrentUser,
    schedules: ScheduleFoldersCollection,
    classes: ScheduleCollection,
    buildings: BuildingsCollection,
    users: UsersCollection,
) -> dict:
    migrate_legacy_classes(current_user, schedules, classes, users)
    folder = find_owned_schedule(schedule_id, current_user, schedules)
    return update_class(class_id, body, folder, current_user, classes, buildings)


@app.delete("/schedule/{class_id}", response_model=ScheduleClassRef)
def delete_class(
    class_id: str,
    current_user: CurrentUser,
    schedules: ScheduleFoldersCollection,
    classes: ScheduleCollection,
    users: UsersCollection,
) -> dict:
    migrate_legacy_classes(current_user, schedules, classes, users)
    folder = find_current_schedule(current_user, schedules, users)
    if folder is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Select a current schedule before deleting classes.",
        )
    return remove_class(class_id, folder, current_user, classes)


@app.delete(
    "/schedules/{schedule_id}/classes/{class_id}",
    response_model=ScheduleClassRef,
)
def delete_class_from_schedule(
    schedule_id: str,
    class_id: str,
    current_user: CurrentUser,
    schedules: ScheduleFoldersCollection,
    classes: ScheduleCollection,
    users: UsersCollection,
) -> dict:
    migrate_legacy_classes(current_user, schedules, classes, users)
    folder = find_owned_schedule(schedule_id, current_user, schedules)
    return remove_class(class_id, folder, current_user, classes)
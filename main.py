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
from schema import Building, BuildingCreate, BuildingDetails, CampusUnit, ParkingLot, ParkingLotCreate, ChatRequest, ChatResponse, Token, UserCreate, UserPublic, UserProfileUpdate, ProfileSummary, FavoritePlace, FavoriteRef, ScheduleClass, ScheduleClassInput
from rag_service import ChatUnavailableError, answer_question
from auth import AuthConfigurationError, CurrentUser, UsersCollection, create_access_token, get_current_user, hash_password, verify_password
from bson import ObjectId
from bson.errors import InvalidId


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
    return {"access_token": create_access_token(user["email"]), "token_type": "bearer"}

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
    return {
        "username": current_user["username"],
        "email": current_user["email"],
        "schedulesCount": database["class_schedules"].count_documents({"user_id": user_id}),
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

    return {"username": body.username, "email": current_user["email"]}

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


# --- Class Schedules ---
WEEKDAY_ORDER = {d: i for i, d in enumerate (
    ["Monday", "Tuesday", "Wednesday", "Thrusday", "Friday", "Saturday", "Sunday"]
)}

def get_schedule_collection(
    database: Annotated[Database, Depends(get_database)],
) -> Collection:
    return database["class_schedules"]

ScheduleCollection = Annotated[Collection, Depends(get_schedule_collection)]

# if invalid ID in URL is not found, no server error
def parse_class_id(class_id: str) -> ObjectId:
    try:
        return ObjectId(class_id)
    except InvalidId:
        raise HTTPException(status_code=404, detail="Class not found")

# stored class for API
def to_schedule_class(document:dict, building_names: dict[int, str]) -> dict:
    return {
        "id": str(document["_id"]),
        "title": document["title"],
        "day": document["day"],
        "start_time": document["start_time"],
        "end_time": document["end_time"],
        "buildingId": document["buildingId"],
        "buildingName": building_names.get(document["buildingId"]),
        "room": document["room"],
        "notes": document.get("notes", ""),       
    }

def building_name_map(buildings: Collection, ids: set[int]) -> dict[int, str]:
    found = buildings.find({"buildingId": {"$in": list(ids)}}, {"buildId": 1, "name": 1})
    return {b["buildingId"]: b["name"] for b in found}

# ensure chosen building exists
def require_building(buildings: Collection, building_id: int ) -> None:
    if buildings.find_one({"buildingId": building_id}, {"_id": 1}) is None:
        raise HTTPException(status_code=422, detail="Building does not exist.")

# weekly schedule: M->S, eariest class first
@app.get("/schedule", response_model=list[ScheduleClass])
def get_schedule(
    current_user: CurrentUser,
    schedule: ScheduleCollection,
    buildings: BuildingsCollection,
) -> list[dict]:
    documents= list(schedule.find({"user_id": current_user["_id"]}))
    documents.sort(key=lambda d: (WEEKDAY_ORDER[d["day"]], d["start_time"]))
    names = building_name_map(buildings, {d["buildingId"] for d in documents})
    return [to_schedule_class(d, names) for d in documents]

# add a class
@app.post("/schedule", response_model=ScheduleClass, status_code=status.HTTP_201_CREATED)
def add_class(
    body: ScheduleClassInput,
    current_user: CurrentUser,
    schedule: ScheduleCollection,
    buildings: BuildingsCollection,
) -> dict:
    require_building(buildings, body.buildingId)
    document = {
        **body.model_dump(),
        "user_id": current_user["_id"],
        "created_at": datetime.now(timezone.utc),
    }
    schedule.insert_one(document)
    return to_schedule_class(document, building_name_map(buildings, {body.buildingId}))

# edit a class
@app.put("/schedule/{class_id}", response_model=ScheduleClass)
def edit_class(
    class_id: str,
    body: ScheduleClassInput,
    current_user: CurrentUser,
    schedule: ScheduleCollection,
    buildings: BuildingsCollection,
) -> dict:
    require_building(buildings, body.buildingId)
    # filter user_id to only edit own classes
    updated = schedule.find_one_and_update(
        {"_id": parse_class_id(class_id), "user_id": current_user["_id"]},
        {"$set": body.model_dump()},
        return_document=ReturnDocument.AFTER,
    )
    if updated is None:
        raise HTTPException(status_code=404, detail="Class not found")
    return to_schedule_class(updated, building_name_map(buildings, {body.buildingId}))

# delete a class
@app.delete("/schedule/{class_id}")
def delete_class(
    class_id: str,
    current_user: CurrentUser,
    schedule: ScheduleCollection,
) -> dict:
    result = schedule.delete_one(
        {"_id": parse_class_id(class_id), "user_id": current_user["_id"]}
    )
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Class not found")
    return {"id": class_id}
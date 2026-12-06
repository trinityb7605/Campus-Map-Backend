from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator
from typing import Annotated, Literal
import re

# share common fields & reject fields API doesn't expect
class _CampusRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")
    
    # require name & category; store map coordinates as 2 numbers
    name: str = Field(min_length=1)
    category: str = Field(min_length=1)
    coordinates: tuple[float, float]

# validate new building before saving
class BuildingCreate(_CampusRecord):
    buildingId: int = Field(gt=0)
    demo_description: str | None = None
    # create separate empty list for each building
    images: list[str] = Field(default_factory=list)

# describe building returned by API, allowing extra database fields
class Building(_CampusRecord):
    model_config = ConfigDict(extra="ignore")
    
    buildingId: int
    demo_description: str | None = None
    images: list[str] = Field(default_factory=list)

# validate new parking lot & require positive ID
class ParkingLotCreate(_CampusRecord):
    lotId: int = Field(gt=0)
    facultyStaff: bool = False
    commuter: bool = False
    visitor: bool = False
    residenceHall: bool = False
    hourly: bool = False

# describe parking lot returned by API
class ParkingLot(_CampusRecord):
    model_config = ConfigDict(extra="ignore")
    
    lotId: int
    facultyStaff: bool = False
    commuter: bool = False
    visitor: bool = False
    residenceHall: bool = False
    hourly: bool = False

# describe department/service shown inside building
class CampusUnit(BaseModel):
    """ University service or Academic department/school
        Don't get own map marker; only shown inside designated 
        building `buildingId` points """
    id: str
    name: str
    category: str | None = None
    buildingId: int | None = None
    room: str | None = None
    description: str | None = None
    phone: str | None = None
    email: str | None = None
    hours: dict[str, str] | None = None
    hours_note: str | None = None
    webpage: str | None = None
    catalog_webpage: str | None = None

# hold compact building information returned with its units
class BuildingSummary(BaseModel):
    # use buildingId as ID in details response
    id: int  # same as buildingId
    name: str
    category: str
    coordinates: tuple[float, float]
    description: str | None = None
    images: list[str] = Field(default_factory=list)

# combine building with departments/services
class BuildingDetails(BaseModel):
    building: BuildingSummary
    services: list[CampusUnit]
    departments: list[CampusUnit]

# store 1 user or assistant message in chat history
class ChatMessage(BaseModel):
    # only these two roles are allowed, and message text can't be blank
    role: Literal["user", "assistant"]
    content: Annotated[str, StringConstraints(min_length=1, max_length=1000)]

# validate chat question & optional earlier messages
class ChatRequest(BaseModel):
    # trim whitespace and limit the question size
    message: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
    # Previous turns of this conversation (oldest first) so follow-up questions work
    history: list[ChatMessage] = Field(default_factory=list, max_length=20)

# describe campus record chat answer used
class ChatSource(BaseModel):
    # limit sources to record types the app knows how to display
    type: Literal["building", "department", "service", "parking"]
    id: str
    name: str
    buildingId: int | None = None  # lets the app open/zoom to this building

# shape answer & optional source list for API response
class ChatResponse(BaseModel):
    answer: str
    sources: list[ChatSource] = Field(default_factory=list)

# ---- user accounts / authentication ----
# validate signup request (extra fields like confirm_password are ignored)
class UserCreate(BaseModel):
    username: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=20)]
    # emails are lowercased so "A@x.com" and "a@x.com" are the same account
    email: Annotated[str, StringConstraints(
        strip_whitespace=True, to_lower=True, max_length=254,
        pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$",
    )]
    password: Annotated[str, StringConstraints(min_length=6, max_length=72)]

    # bcrypt only uses the first 72 BYTES (emoji/accents take more than 1 byte each)
    @field_validator("password")
    @classmethod
    def password_fits_bcrypt(cls, value: str) -> str:
        if len(value.encode("utf-8")) > 72:
            raise ValueError("Password is too long (72 bytes max).")
        return value

# user info that is safe to send back (never includes the password hash)
class UserPublic(BaseModel):
    id: str
    username: str
    email: str

    # MongoDB documents store the id as ObjectId "_id"; expose it as a string "id"
    @model_validator(mode="before")
    @classmethod
    def _id_from_mongo(cls, data):
        if isinstance(data, dict) and "id" not in data and "_id" in data:
            data = {**data, "id": str(data["_id"])}
        return data

# allow the profile owner to change their public username
class UserProfileUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: Annotated[str, StringConstraints(
        strip_whitespace=True, min_length=3, max_length=20
    )]

# profile details and counts displayed by the profile screen
class ProfileSummary(UserPublic):
    schedulesCount: int
    favoritesCount: int

# login response in the OAuth2 bearer format
class Token(BaseModel):
    access_token: str
    token_type: str = "Bearer"

# saved locations, joins building/parking details for Favorites screen
class FavoritePlace(BaseModel):
    kind: Literal["building", "parking"]
    id: int     # buildingId or lotId
    name: str
    category: str
    coordinates: tuple[float, float]

# response for add/remove favorite
class FavoriteRef(BaseModel):
    kind: Literal["building", "parking"]
    id: int

# parameters for class schedules
Weekday = Literal["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
TimeOfDay = Annotated[str, StringConstraints(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")]

# schedule folder name used when creating or renaming a schedule
class ScheduleNameInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]

# fields add & edit Class form sends
class ScheduleClassInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=50)]
    day: Weekday
    start_time: TimeOfDay
    end_time: TimeOfDay
    buildingId: int = Field(gt=0)
    room: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=10)]
    notes: Annotated[str, StringConstraints(strip_whitespace=True, max_length=75)] = ""

    @model_validator(mode="after")
    def end_after_start(self):
        if self.end_time <= self.start_time:
            raise ValueError("End of time must be after start time.")
        return self

# saved class returned to app
class ScheduleClass(BaseModel):
    id: str
    title: str
    day: Weekday
    start_time: str
    end_time: str
    buildingId: int
    buildingName: str | None = None
    room: str
    notes: str = ""

# schedule folder shown in the schedules list
class ScheduleSummary(BaseModel):
    id: str
    name: str
    isCurrent: bool
    classCount: int

# schedule folder and its class entries
class ScheduleDetails(ScheduleSummary):
    classes: list[ScheduleClass]

class ScheduleRef(BaseModel):
    id: str

class ScheduleClassRef(BaseModel):
    id: str

# ---- Connections & location sharing (chat) ----
# one row of "Find People" results (never exposes email)
class UserSearchResult(BaseModel):
    id: str
    username: str
    relationship: Literal["none", "connected", "requested", "incoming"]

# ask another user to connect
class ConnectionRequestCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    userId: str

# result of sending a request (status "connected" if they had already asked me)
class ConnectionRequestResult(BaseModel):
    id: str
    userId: str
    status: Literal["pending", "connected"]

# accepted connection + who is sharing location with whom
class ConnectionOut(BaseModel):
    id: str                 # the OTHER user's id
    username: str
    sharesWithMe: bool      # they share their location with me
    sharingWithThem: bool   # I share my location with them

# pending request (direction is from the current user's point of view)
class ConnectionRequestOut(BaseModel):
    id: str                 # request id (used to accept/decline)
    userId: str             # the OTHER user's id
    username: str
    direction: Literal["incoming", "outgoing"]

class ConnectionsResponse(BaseModel):
    connections: list[ConnectionOut]
    requests: list[ConnectionRequestOut]

class SharingOut(BaseModel):
    userId: str
    sharing: bool

class RequestRef(BaseModel):
    id: str

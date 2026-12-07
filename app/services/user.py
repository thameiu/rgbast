from sqlmodel import select, delete
from sqlalchemy import func
import difflib

from app.models.user import User
from app.models.folder import Folder
from app.models.palette import Palette
from app.models.colleague import Colleague
from app.schemas.user import UserCreate, UserGetResponse, UserUpdateMe
from app.core.database import SessionDep
from pwdlib import PasswordHash
from app.services.colleague import ColleagueService


class UserService:
    def create_user(userSchema: UserCreate, session: SessionDep):
        """Stage a new user row in the session without committing.

        The caller is responsible for committing after any side-effect that must
        succeed before the row is persisted (e.g. sending a verification email).
        If that side-effect fails, a plain ``session.rollback()`` discards the
        pending insert and no username/email is reserved.
        """
        newUser = User(**userSchema.model_dump(exclude={"verify_type"}))

        hasher = PasswordHash.recommended()
        newUser.password = hasher.hash(newUser.password)

        session.add(newUser)
        session.flush()
        session.refresh(newUser)
        return newUser

    def get_user_from_username(username: str, session: SessionDep):
        query = select(User).where(User.username == username)
        user = session.exec(query).first()
        if user is None:
            return None
        colleagues_count = ColleagueService.count_colleagues(user.id, session)
        return UserGetResponse(
            profile_color=user.profile_color,
            id=user.id,
            username=user.username,
            firstname=user.firstname,
            lastname=user.lastname,
            birthdate=user.birthdate,
            colleagues_count=colleagues_count,
        )

    @staticmethod
    def get_user_model_by_username(username: str, session: SessionDep) -> User | None:
        return session.exec(select(User).where(User.username == username)).first()

    @staticmethod
    def get_user_model_by_email(email: str, session: SessionDep) -> User | None:
        return session.exec(
            select(User).where(func.lower(User.email) == email.strip().lower())
        ).first()

    @staticmethod
    def update_me(user_id: int, update_schema: UserUpdateMe, session: SessionDep) -> tuple[User, bool]:
        user = session.get(User, user_id)
        if not user:
            raise ValueError("User not found.")

        username_changed = False

        if update_schema.username is not None:
            next_username = update_schema.username.strip()
            if not next_username:
                raise ValueError("Username cannot be empty.")
            if next_username != user.username:
                existing = session.exec(select(User).where(User.username == next_username)).first()
                if existing:
                    raise ValueError("This username is already taken.")
                user.username = next_username
                username_changed = True

        if update_schema.firstname is not None:
            user.firstname = update_schema.firstname.strip() or None
        if update_schema.lastname is not None:
            user.lastname = update_schema.lastname.strip() or None
        if update_schema.profile_color is not None:
            user.profile_color = update_schema.profile_color

        session.add(user)
        session.commit()
        session.refresh(user)
        return user, username_changed

    @staticmethod
    def delete_me(user_id: int, session: SessionDep) -> None:
        user = session.get(User, user_id)
        if not user:
            raise ValueError("User not found.")

        from app.models.project import Project, ProjectAccess, ProjectInvitation
        from app.models.color_bookmark import Color_Bookmark
        from app.services.project_content import ProjectContentService
        owned_projects = list(session.exec(select(Project.id).where(Project.creator_id == user_id)).all())
        for project_id in owned_projects:
            ProjectContentService.delete_contents(project_id, session)

        palette_ids = session.exec(
            select(Palette.id).where(Palette.user_id == user_id)
        ).all()
        for palette_id in palette_ids:
            ProjectContentService.delete_palette_data(session.get(Palette, palette_id), session)
        session.flush()

        # Shared project folders survive their original creator's account.
        for folder in session.exec(select(Folder).where(Folder.user_id == user_id, Folder.project_id.is_not(None))).all():
            folder.user_id = session.get(Project, folder.project_id).creator_id
            session.add(folder)
        folder_ids = session.exec(select(Folder.id).where(Folder.user_id == user_id, Folder.project_id.is_(None))).all()
        if folder_ids:
            session.exec(delete(Folder).where(Folder.id.in_(folder_ids)))

        session.exec(
            delete(Colleague).where(
                (Colleague.from_user_id == user_id)
                | (Colleague.to_user_id == user_id)
            )
        )

        session.exec(delete(Color_Bookmark).where((Color_Bookmark.user_id == user_id) | Color_Bookmark.project_id.in_(owned_projects)))
        owned = select(Project.id).where(Project.creator_id == user_id)
        session.exec(delete(ProjectAccess).where((ProjectAccess.user_id == user_id) | ProjectAccess.project_id.in_(owned)))
        session.exec(delete(ProjectInvitation).where(
            (ProjectInvitation.user_id == user_id) | (ProjectInvitation.inviter_id == user_id)
            | ProjectInvitation.project_id.in_(owned)))
        session.exec(delete(Project).where(Project.creator_id == user_id))

        session.delete(user)
        session.commit()

    def search_users(query: str, session: SessionDep, limit: int = 100):
        needle = query.strip().lower()
        if not needle:
            return []

        contains = f"%{needle}%"
        starts = f"{needle}%"
        candidate_limit = max(limit * 8, 240)
        users = session.exec(
            select(User)
            .where(
                User.username.ilike(contains)
                | User.firstname.ilike(contains)
                | User.lastname.ilike(contains)
            )
            .order_by(
                User.username.ilike(starts).desc(),
                User.firstname.ilike(starts).desc(),
                User.lastname.ilike(starts).desc(),
                User.username.asc(),
            )
            .limit(candidate_limit)
        ).all()
        scored: list[tuple[float, User]] = []
        for user in users:
            username = (user.username or "").lower()
            firstname = (user.firstname or "").lower()
            lastname = (user.lastname or "").lower()

            username_ratio = difflib.SequenceMatcher(None, needle, username).ratio()
            firstname_ratio = difflib.SequenceMatcher(None, needle, firstname).ratio() if firstname else 0.0
            lastname_ratio = difflib.SequenceMatcher(None, needle, lastname).ratio() if lastname else 0.0
            score = max(username_ratio, firstname_ratio * 0.95, lastname_ratio * 0.95)

            if needle in username:
                score += 0.35
            elif needle in firstname:
                score += 0.3
            elif needle in lastname:
                score += 0.3

            if username.startswith(needle):
                score += 0.2
            if firstname and firstname.startswith(needle):
                score += 0.15
            if lastname and lastname.startswith(needle):
                score += 0.15

            if score >= 0.26:
                scored.append((score, user))

        scored.sort(key=lambda item: (-item[0], item[1].username.lower()))
        top = scored[:limit]
        return [
            {
                "id": user.id,
                "username": user.username,
                "firstname": user.firstname,
                "profile_color": user.profile_color,
                "lastname": user.lastname,
            }
            for _, user in top
        ]

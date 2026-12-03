from datetime import timezone, datetime
from sqlmodel import delete, desc, select
import re
from fastapi import HTTPException
from app.utils.palette_conflict import changed_colors

from app.core.database import SessionDep
from app.models.folder import Folder
from app.models.palette import (
    Palette,
    Palette_Branch,
    Palette_Change,
    Palette_Color,
    Palette_Snapshot,
)
from app.models.user import User
from app.models.project import Project
from app.services.project import ProjectService
from app.schemas.palette import PaletteCreate, PaletteSnapshotSave, PaletteUpdate, PaletteColorSave
from app.services.color import ColorService
from app.utils.lexicographic_ranker import LexicographicRanker
from app.utils.palette_diff import diff_colors

try:
    import colornames as _cn
    _CN_AVAILABLE = True
except ImportError:
    _cn = None  # type: ignore
    _CN_AVAILABLE = False


class PaletteService:
    @staticmethod
    def _normalize_search_hex(hex_value: str) -> str:
        value = (hex_value or "").strip().lstrip("#")
        if not value:
            raise ValueError("Color filters cannot be empty.")
        if not re.match(r"^[0-9a-fA-F]{6}$", value):
            raise ValueError(f"Invalid color filter: {hex_value}")
        return value.upper()

    @staticmethod
    def _similar_label_bucket(label: str | None) -> set[str]:
        if not label:
            return set()
        base = label.strip().lower()
        bucket = {base}
        if not _CN_AVAILABLE:
            return bucket
        try:
            dominant = base.split()[-1]
            for name in _cn._colors.keys():  # type: ignore[attr-defined]
                lowered = str(name).strip().lower()
                if dominant in lowered:
                    bucket.add(lowered)
                if len(bucket) >= 240:
                    break
        except Exception:
            return {base}
        return bucket

    @staticmethod
    def _assert_palette_name(title: str) -> None:
        pattern = r"^[a-zA-Z0-9._-]+$"
        if not re.match(pattern, title):
            raise ValueError("Title is invalid.")

    @staticmethod
    def _get_user(user_id: int, session: SessionDep) -> User:
        user = session.get(User, user_id)
        if not user:
            raise ValueError("User not found.")
        return user

    @staticmethod
    def _assert_folder_owner(folder_id: int | None, user_id: int, session: SessionDep, project_id=None) -> Folder | None:
        if folder_id is None:
            return None
        folder = session.get(Folder, folder_id)
        if not folder:
            raise ValueError("Folder not found.")
        if folder.project_id != project_id:
            raise ValueError("Folder belongs to another space.")
        if project_id is None and folder.user_id != user_id:
            raise PermissionError("You do not have permission to use this folder.")
        return folder

    @staticmethod
    def _get_folder_path(folder_id: int | None, session: SessionDep) -> list[str]:
        if folder_id is None:
            return []
        names: list[str] = []
        seen: set[int] = set()
        current_id = folder_id
        while current_id is not None:
            if current_id in seen:
                raise ValueError("Folder hierarchy is invalid.")
            seen.add(current_id)
            folder = session.get(Folder, current_id)
            if not folder:
                raise ValueError("Folder not found.")
            names.append(folder.name)
            current_id = folder.parent_folder_id
        names.reverse()
        return names

    @staticmethod
    def _resolve_folder_path(user_id: int, folder_names: list[str], session: SessionDep, project_id=None) -> int | None:
        parent_id: int | None = None
        for name in folder_names:
            query = select(Folder).where(
                (Folder.user_id == user_id) if project_id is None else (Folder.project_id == project_id),
                Folder.project_id.is_(None) if project_id is None else Folder.project_id == project_id,
                Folder.name == name,
            )
            if parent_id is None:
                query = query.where(Folder.parent_folder_id.is_(None))
            else:
                query = query.where(Folder.parent_folder_id == parent_id)
            folder = session.exec(query).first()
            if not folder:
                raise ValueError("Folder path not found.")
            parent_id = folder.id
        return parent_id

    @staticmethod
    def _assert_path_length(username: str, folder_path: list[str], palette_title: str, project_id=None, session=None) -> None:
        full_path = "/users/" + "/".join([username] + folder_path + [palette_title])
        if project_id is not None:
            project = session.get(Project, project_id)
            creator = session.get(User, project.creator_id)
            full_path = "/projects/" + "/".join([creator.username, project.slug] + folder_path + [palette_title])
        if len(full_path) > 300:
            raise ValueError("Palette path is too long.")

    @staticmethod
    def _ensure_palette_unique(
        user_id: int,
        folder_id: int | None,
        title: str,
        session: SessionDep,
        ignore_palette_id: int | None = None,
        project_id: int | None = None,
    ) -> None:
        query = select(Palette).where(
            (Palette.user_id == user_id) if project_id is None else (Palette.project_id == project_id),
            Palette.project_id.is_(None) if project_id is None else Palette.project_id == project_id,
            Palette.title == title,
        )
        if folder_id is None:
            query = query.where(Palette.folder_id.is_(None))
        else:
            query = query.where(Palette.folder_id == folder_id)
        if ignore_palette_id is not None:
            query = query.where(Palette.id != ignore_palette_id)
        if session.exec(query).first():
            raise ValueError("Palette name already exists in this folder.")
    @staticmethod
    def _assert_palette_owner(palette_id: int, user_id: int, session: SessionDep) -> Palette:
        palette = PaletteService.get_palette(palette_id, session, user_id)
        if not palette:
            raise ValueError("Palette not found.")
        if palette.project_id is not None:
            ProjectService.require(palette.project_id, user_id, session, "edit_palettes")
        elif palette.user_id != user_id:
            raise PermissionError("You do not have permission to modify this palette.")
        return palette

    @staticmethod
    def _delete_snapshots_and_related(snapshot_ids: list[int], session: SessionDep) -> tuple[int, int, int]:
        if not snapshot_ids:
            return 0, 0, 0

        deleted_changes = session.exec(
            delete(Palette_Change).where(Palette_Change.new_snapshot_id.in_(snapshot_ids))
        ).rowcount or 0

        deleted_changes += session.exec(
            delete(Palette_Change).where(Palette_Change.previous_snapshot_id.in_(snapshot_ids))
        ).rowcount or 0

        deleted_colors = session.exec(
            delete(Palette_Color).where(Palette_Color.palette_snapshot_id.in_(snapshot_ids))
        ).rowcount or 0

        deleted_snapshots = session.exec(
            delete(Palette_Snapshot).where(Palette_Snapshot.id.in_(snapshot_ids))
        ).rowcount or 0

        return deleted_snapshots, deleted_colors, deleted_changes

    @staticmethod
    def _snapshot_to_commit(snap: Palette_Snapshot, session: SessionDep):
        colors = PaletteService.get_snapshot_state(snap, session)
        added, deleted, modified = PaletteService.get_diff_counts(snap.id, session)
        return {
            "id": snap.id,
            "palette_id": snap.palette_id,
            "parent_snapshot_id": snap.parent_snapshot_id,
            "branch_id": snap.branch_id,
            "comment": snap.comment,
            "author": snap.author,
            "created_at": snap.created_at,
            "palette_colors": [{"hex": c.hex, "label": c.label} for c in colors],
            "colors_added": added,
            "colors_deleted": deleted,
            "colors_modified": modified,
        }

    # Creates a new palette along with its initial snapshot and starting colors.
    def create_palette(paletteSchema: PaletteCreate, user_id: int, session: SessionDep):
        project_id = paletteSchema.project_id
        if project_id is not None:
            ProjectService.require(project_id, user_id, session, "add_palettes", lock=True)
        folder_id = paletteSchema.folder_id
        if folder_id is None and paletteSchema.folder_path:
            folder_id = PaletteService._resolve_folder_path(
                user_id, paletteSchema.folder_path, session, project_id
            )

        PaletteService._assert_palette_name(paletteSchema.title)
        PaletteService._assert_folder_owner(folder_id, user_id, session, project_id)
        PaletteService._ensure_palette_unique(
            user_id, folder_id, paletteSchema.title, session, project_id=project_id
        )

        user = PaletteService._get_user(user_id, session)
        folder_path = PaletteService._get_folder_path(folder_id, session)
        PaletteService._assert_path_length(user.username, folder_path, paletteSchema.title, project_id, session)

        new_palette = Palette(
            project_id=project_id,
            user_id=user_id,
            title=paletteSchema.title,
            description=paletteSchema.description,
            folder_id=folder_id,
        )
        session.add(new_palette)
        session.flush()

        new_snapshot = Palette_Snapshot(
            palette_id=new_palette.id,
            author=PaletteService._get_user(user_id, session).username,
            branch_id=None,
            comment="Initial palette creation",
        )
        session.add(new_snapshot)
        session.flush()

        keys = LexicographicRanker.initial_keys(len(paletteSchema.palette_colors))
        for i, color_schema in enumerate(paletteSchema.palette_colors):
            new_color = Palette_Color(
                palette_snapshot_id=new_snapshot.id,
                hex=color_schema.hex,
                label=color_schema.label,
                position_key=keys[i],
            )
            session.add(new_color)

        session.commit()
        session.refresh(new_palette)
        return new_palette

    # Retrieves a palette by its ID.
    def get_palette(palette_id: int, session: SessionDep, user_id=None):
        palette = session.get(Palette, palette_id)
        if palette and palette.project_id is not None:
            ProjectService.require(palette.project_id, user_id if user_id is not None else session.info.get("viewer_id"), session)
        return palette

    # Resolves a palette by username and folder path (e.g. "folder/sub/palette").
    def get_palette_by_path(username: str, path: str, session: SessionDep) -> Palette:
        user = session.exec(select(User).where(User.username == username)).first()
        if not user:
            raise ValueError("User not found.")

        segments = [seg for seg in path.split("/") if seg]
        if not segments:
            raise ValueError("Palette path is invalid.")

        palette_title = segments[-1]
        folder_names = segments[:-1]
        folder_id = PaletteService._resolve_folder_path(user.id, folder_names, session)

        query = select(Palette).where(
            Palette.user_id == user.id,
            Palette.project_id.is_(None),
            Palette.title == palette_title,
        )
        if folder_id is None:
            query = query.where(Palette.folder_id.is_(None))
        else:
            query = query.where(Palette.folder_id == folder_id)
        palette = session.exec(query).first()
        if not palette:
            raise ValueError("Palette not found.")
        return palette

    # Retrieves all palettes for a username with the latest main-branch snapshot.
    def get_palettes_by_username(username: str, session: SessionDep):
        user = session.exec(select(User).where(User.username == username)).first()
        if not user:
            raise ValueError("User not found.")

        palettes = session.exec(
            select(Palette)
            .where(Palette.user_id == user.id, Palette.project_id.is_(None))
            .order_by(desc(Palette.created_at), desc(Palette.id))
        ).all()

        result = []
        for palette in palettes:
            folder_path = PaletteService._get_folder_path(palette.folder_id, session)
            latest_snapshot, _ = PaletteService.get_latest_palette_snapshot(
                palette.id, session, branch_id=None
            )
            result.append(
                {
                    "id": palette.id,
                    "title": palette.title,
                    "description": palette.description,
                    "folder_id": palette.folder_id,
                    "folder_path": folder_path,
                    "created_at": palette.created_at,
                    "latest_main_snapshot": (
                        PaletteService._snapshot_to_commit(latest_snapshot, session)
                        if latest_snapshot
                        else None
                    ),
                }
            )

        return {"username": username, "palettes": result}

    @staticmethod
    def search_palettes(
        session: SessionDep,
        title_query: str | None = None,
        colors: list[str] | None = None,
        color_mode: str = "exact",
        limit: int = 100,
    ):
        normalized_title = (title_query or "").strip().lower()
        normalized_colors = [PaletteService._normalize_search_hex(c) for c in (colors or [])]

        if color_mode not in {"exact", "similar"}:
            raise ValueError("color_mode must be 'exact' or 'similar'.")
        if not normalized_title and not normalized_colors:
            return []

        query = (
            select(Palette, User.username)
            .join(User, User.id == Palette.user_id)
            .where(Palette.project_id.is_(None))
            .order_by(desc(Palette.created_at), desc(Palette.id))
        )
        if normalized_title:
            query = query.where(Palette.title.ilike(f"%{normalized_title}%"))

        query_similarity_targets: list[dict] = []
        if color_mode == "similar":
            for hex_value in normalized_colors:
                r, g, b = ColorService._hex_to_rgb(hex_value)
                label = ColorService._closest_name(hex_value, r, g, b)
                query_similarity_targets.append(
                    {
                        "rgb": (r, g, b),
                        "bucket": PaletteService._similar_label_bucket(label),
                    }
                )

        candidate_limit = max(limit * 4, 200)
        palette_rows = session.exec(query.limit(candidate_limit)).all()
        if not palette_rows:
            return []

        matched: list[dict] = []
        for palette, owner_username in palette_rows:
            latest_snapshot, latest_colors_objs = PaletteService.get_latest_palette_snapshot(
                palette.id,
                session,
                branch_id=None,
            )
            if not latest_snapshot:
                continue
            latest_colors = [{"hex": c.hex, "label": c.label} for c in latest_colors_objs]
            palette_hexes = {c.hex.upper() for c in latest_colors_objs}

            if normalized_colors and color_mode == "exact":
                if not all(hex_value in palette_hexes for hex_value in normalized_colors):
                    continue

            if normalized_colors and color_mode == "similar":
                palette_rgbs = [ColorService._hex_to_rgb(c.hex) for c in latest_colors_objs]
                palette_labels = [(c.label or "").strip().lower() for c in latest_colors_objs]

                def _close_enough(target_rgb: tuple[int, int, int]) -> bool:
                    return any(
                        ((pr - target_rgb[0]) ** 2 + (pg - target_rgb[1]) ** 2 + (pb - target_rgb[2]) ** 2) ** 0.5 <= 68
                        for pr, pg, pb in palette_rgbs
                    )

                def _label_match(bucket: set[str]) -> bool:
                    if not bucket:
                        return False
                    return any(label in bucket for label in palette_labels if label)

                target_ok = True
                for target in query_similarity_targets:
                    if _label_match(target["bucket"]):
                        continue
                    if _close_enough(target["rgb"]):
                        continue
                    target_ok = False
                    break

                if not target_ok:
                    continue

            matched.append(
                {
                    "id": palette.id,
                    "owner_username": owner_username,
                    "title": palette.title,
                    "description": palette.description,
                    "folder_path": PaletteService._get_folder_path(palette.folder_id, session),
                    "created_at": palette.created_at,
                    "latest_main_snapshot_created_at": latest_snapshot.created_at,
                    "palette_colors": latest_colors,
                }
            )
            if len(matched) >= limit:
                break

        return matched

    @staticmethod
    def get_recent_palette_items(
        session: SessionDep,
        limit: int = 24,
        owner_user_ids: set[int] | None = None,
    ):
        snapshot_query = (
            select(Palette_Snapshot, Palette, User.username)
            .join(Palette, Palette.id == Palette_Snapshot.palette_id)
            .join(User, User.id == Palette.user_id)
            .where(Palette_Snapshot.branch_id.is_(None), Palette.project_id.is_(None))
            .order_by(desc(Palette_Snapshot.created_at), desc(Palette_Snapshot.id))
        )
        if owner_user_ids is not None:
            if not owner_user_ids:
                return []
            snapshot_query = snapshot_query.where(Palette.user_id.in_(owner_user_ids))

        rows = session.exec(snapshot_query.limit(max(limit * 5, 80))).all()
        seen_palette_ids: set[int] = set()
        items: list[dict] = []

        for snapshot, palette, owner_username in rows:
            if palette.id in seen_palette_ids:
                continue
            seen_palette_ids.add(palette.id)
            colors = PaletteService.get_snapshot_state(snapshot, session)
            items.append(
                {
                    "id": palette.id,
                    "owner_username": owner_username,
                    "title": palette.title,
                    "description": palette.description,
                    "folder_path": PaletteService._get_folder_path(palette.folder_id, session),
                    "created_at": palette.created_at,
                    "latest_main_snapshot_created_at": snapshot.created_at,
                    "palette_colors": [{"hex": c.hex, "label": c.label} for c in colors],
                }
            )
            if len(items) >= limit:
                break

        return items

    # Reconstructs the active color list for a specific snapshot by resolving past changes.
    def get_snapshot_state(
        snapshot: Palette_Snapshot, session: SessionDep
    ) -> list[Palette_Color]:
        current_snapshot = snapshot
        active_colors: dict[int, Palette_Color] = {}
        deleted_color_ids: set[int] = set()

        while current_snapshot:
            changes = session.exec(
                select(Palette_Change).where(
                    Palette_Change.new_snapshot_id == current_snapshot.id
                )
            ).all()
            for change in changes:
                if change.new_color_id is None and change.previous_color_id is not None:
                    deleted_color_ids.add(change.previous_color_id)
                elif change.new_color_id is not None:
                    if (
                        change.new_color_id not in deleted_color_ids
                        and change.new_color_id not in active_colors
                    ):
                        color = session.exec(
                            select(Palette_Color).where(
                                Palette_Color.id == change.new_color_id
                            )
                        ).first()
                        if color:
                            active_colors[color.id] = color
                    if change.previous_color_id is not None:
                        deleted_color_ids.add(change.previous_color_id)

            base_colors = session.exec(
                select(Palette_Color).where(
                    Palette_Color.palette_snapshot_id == current_snapshot.id
                )
            ).all()
            for color in base_colors:
                if color.id not in deleted_color_ids and color.id not in active_colors:
                    active_colors[color.id] = color

            if current_snapshot.parent_snapshot_id:
                current_snapshot = session.exec(
                    select(Palette_Snapshot).where(
                        Palette_Snapshot.id == current_snapshot.parent_snapshot_id
                    )
                ).first()
            else:
                break

        return sorted(active_colors.values(), key=lambda c: c.position_key)

    # Retrieves the most recent snapshot for a palette and its active colors.
    def get_latest_palette_snapshot(
        palette_id: int,
        session: SessionDep,
        branch_id: int | None = None,
        include_all_branches: bool = False,
    ) -> tuple[Palette_Snapshot | None, list[Palette_Color]]:
        query = select(Palette_Snapshot).where(
            Palette_Snapshot.palette_id == palette_id
        )
        if not include_all_branches:
            if branch_id is None:
                query = query.where(Palette_Snapshot.branch_id.is_(None))
            else:
                query = query.where(Palette_Snapshot.branch_id == branch_id)

        query = query.order_by(
            desc(Palette_Snapshot.id)
        )
        latest_snapshot = session.exec(query).first()

        if not latest_snapshot:
            return None, []

        return latest_snapshot, PaletteService.get_snapshot_state(
            latest_snapshot, session
        )

    # Retrieves a branch by id and validates it belongs to a palette.
    def get_palette_branch(
        palette_id: int, branch_id: int, session: SessionDep
    ) -> Palette_Branch | None:
        return session.exec(
            select(Palette_Branch).where(
                Palette_Branch.id == branch_id,
                Palette_Branch.palette_id == palette_id,
            )
        ).first()

    # Calculates the number of added, deleted, and modified colors for a given snapshot.
    def get_diff_counts(snap_id: int, session: SessionDep):
        changes = session.exec(
            select(Palette_Change).where(Palette_Change.new_snapshot_id == snap_id)
        ).all()
        added, deleted, modified = 0, 0, 0
        for c in changes:
            if c.previous_color_id and c.new_color_id:
                modified += 1
            elif c.new_color_id:
                added += 1
            elif c.previous_color_id:
                deleted += 1
        return added, deleted, modified

    # Builds a graph of a palette's history, grouping snapshots by explicit branches.
    def get_palette_history(palette: Palette, session: SessionDep, owner_username: str):
        palette_id = palette.id
        main_snapshots = session.exec(
            select(Palette_Snapshot)
            .where(Palette_Snapshot.palette_id == palette_id)
            .where(Palette_Snapshot.branch_id.is_(None))
            .order_by(desc(Palette_Snapshot.created_at), desc(Palette_Snapshot.id))
        ).all()

        branches = session.exec(
            select(Palette_Branch)
            .where(Palette_Branch.palette_id == palette_id)
            .order_by(Palette_Branch.created_at)
        ).all()

        folder_path = PaletteService._get_folder_path(palette.folder_id, session)

        return {
            "palette_id": palette_id,
            "project": ProjectService.serialize(session.get(Project, palette.project_id), session.info.get("viewer_id"), session) if palette.project_id is not None else None,
            "owner_username": owner_username,
            "title": palette.title,
            "description": palette.description,
            "folder_path": folder_path,
            "main": [PaletteService._snapshot_to_commit(snap, session) for snap in main_snapshots],
            "branches": [
                {
                    "id": branch.id,
                    "title": branch.title,
                    "merged_at": branch.merged_at,
                    "is_merged": branch.merged_at is not None,
                    "snapshots": [
                        PaletteService._snapshot_to_commit(snap, session)
                        for snap in session.exec(
                            select(Palette_Snapshot)
                            .where(
                                Palette_Snapshot.palette_id == palette_id,
                                Palette_Snapshot.branch_id == branch.id,
                            )
                            .order_by(desc(Palette_Snapshot.created_at), desc(Palette_Snapshot.id))
                        ).all()
                    ],
                }
                for branch in branches
            ],
        }

    # Update metadata and optionally move or clone a palette into another space.
    def update_palette(
        palette_id: int,
        updateSchema: PaletteUpdate,
        user_id: int,
        session: SessionDep,
    ) -> Palette:
        palette = PaletteService._assert_palette_owner(palette_id, user_id, session)

        next_title = updateSchema.title if updateSchema.title is not None else palette.title
        next_description = (
            updateSchema.description
            if updateSchema.description is not None
            else palette.description
        )
        next_folder_id = (
            updateSchema.folder_id
            if "folder_id" in updateSchema.model_fields_set
            else palette.folder_id
        )

        # Omitted project_id keeps the current space; explicit null targets personal space.
        next_project_id = (
            updateSchema.project_id
            if "project_id" in updateSchema.model_fields_set
            else palette.project_id
        )
        changing_space = next_project_id != palette.project_id
        if changing_space:
            if next_project_id is not None:
                ProjectService.require(next_project_id, user_id, session, "add_palettes", lock=True)
            elif updateSchema.transfer_mode == "move" and palette.user_id != user_id:
                raise PermissionError("Only the palette creator can move it to personal space.")
            if updateSchema.transfer_mode == "move" and palette.project_id is not None:
                ProjectService.require(palette.project_id, user_id, session, "remove_palettes", lock=True)
            if "folder_id" not in updateSchema.model_fields_set:
                next_folder_id = None
        PaletteService._assert_palette_name(next_title)
        PaletteService._assert_folder_owner(next_folder_id, user_id, session, next_project_id)
        if changing_space and updateSchema.transfer_mode == "copy":
            _, colors = PaletteService.get_latest_palette_snapshot(palette.id, session)
            return PaletteService.create_palette(
                PaletteCreate(
                    title=next_title,
                    description=next_description or "",
                    project_id=next_project_id,
                    folder_id=next_folder_id,
                    palette_colors=[PaletteColorSave(hex=c.hex, label=c.label) for c in colors],
                ),
                user_id,
                session,
            )
        PaletteService._ensure_palette_unique(
            palette.user_id, next_folder_id, next_title, session, ignore_palette_id=palette.id, project_id=next_project_id
        )
        user = PaletteService._get_user(palette.user_id, session)
        folder_path = PaletteService._get_folder_path(next_folder_id, session)
        PaletteService._assert_path_length(user.username, folder_path, next_title, next_project_id, session)
        palette.project_id = next_project_id

        palette.title = next_title
        palette.description = next_description
        palette.folder_id = next_folder_id
        session.add(palette)
        session.commit()
        session.refresh(palette)
        return palette

    # Creates a branch and applies default naming when no title is provided.
    def create_palette_branch(
        palette_id: int,
        session: SessionDep,
        branch_title: str | None = None,
    ) -> Palette_Branch:
        if branch_title:
            title = branch_title
        else:
            branch_count = session.exec(
                select(Palette_Branch).where(Palette_Branch.palette_id == palette_id)
            ).all()
            title = f"Branch {len(branch_count) + 2}"

        new_branch = Palette_Branch(palette_id=palette_id, title=title)
        session.add(new_branch)
        session.flush()
        return new_branch

    @staticmethod
    def _default_snapshot_comment(
        palette_id: int,
        branch_id: int | None,
        session: SessionDep,
    ) -> str:
        query = select(Palette_Snapshot).where(Palette_Snapshot.palette_id == palette_id)
        if branch_id is None:
            query = query.where(Palette_Snapshot.branch_id.is_(None))
        else:
            query = query.where(Palette_Snapshot.branch_id == branch_id)

        snapshot_number = len(session.exec(query).all()) + 1
        comment = f"snapshot n°{snapshot_number}"
        if branch_id is not None:
            branch = session.get(Palette_Branch, branch_id)
            if branch:
                comment += f"-{branch.title}"
        return comment

    # Creates a snapshot and records its diff against a previous snapshot.
    def create_snapshot_with_changes(
        palette_id: int,
        previous_snapshot: Palette_Snapshot,
        previous_colors: list[Palette_Color],
        new_inputs,
        comment: str,
        branch_id: int | None,
        session: SessionDep,
        author: str | None = None,
    ) -> tuple[Palette_Snapshot, list[Palette_Change]]:
        diff = diff_colors(previous_colors, new_inputs)
        if all(change.old_index is not None and change.new_index is not None
               and not change.fields for change in diff):
            raise ValueError("No changes detected in palette colors.")

        new_snapshot = Palette_Snapshot(
            palette_id=palette_id,
            parent_snapshot_id=previous_snapshot.id,
            author=author,
            branch_id=branch_id,
            comment=comment,
        )
        session.add(new_snapshot)
        session.flush()

        # Keep unchanged rows as rank anchors. Only edited or moved colors need
        # a new row; their previous id remains linked in Palette_Change.
        final_colors = {
            change.new_index: previous_colors[change.old_index]
            for change in diff
            if change.old_index is not None and change.new_index is not None
            and not change.fields
        }
        changes_to_record = []
        for change in diff:
            previous_color = previous_colors[change.old_index] if change.old_index is not None else None
            if change.new_index is None:
                new_color = None
            elif change.new_index in final_colors:
                continue
            else:
                index = change.new_index
                left = final_colors.get(index - 1)
                right = next((final_colors[j] for j in range(index + 1, len(new_inputs))
                              if j in final_colors), None)
                color = new_inputs[index]
                new_color = Palette_Color(
                    palette_snapshot_id=new_snapshot.id,
                    hex=color.hex.upper(),
                    label=color.label or None,
                    position_key=LexicographicRanker.midpoint(
                        left.position_key if left else None,
                        right.position_key if right else None,
                    ),
                )
                session.add(new_color)
                session.flush()
                final_colors[index] = new_color
            recorded = Palette_Change(
                previous_snapshot_id=previous_snapshot.id,
                new_snapshot_id=new_snapshot.id,
                previous_color_id=previous_color.id if previous_color else None,
                new_color_id=new_color.id if new_color else None,
            )
            session.add(recorded)
            changes_to_record.append(recorded)

        return new_snapshot, changes_to_record

    # Creates a new snapshot with calculated differences compared to its parent snapshot.
    def save_palette(
        palette_id: int,
        saveSchema: PaletteSnapshotSave,
        user_id: int,
        session: SessionDep,
    ):
        palette = session.exec(select(Palette).where(Palette.id == palette_id).with_for_update()).first()
        if not palette:
            raise ValueError("Palette not found.")
        if palette.project_id is not None:
            ProjectService.require(palette.project_id, user_id, session, "edit_palettes")
        elif palette.user_id != user_id:
            raise PermissionError("You do not have permission to modify this palette.")

        if saveSchema.create_branch and saveSchema.branch_id is not None:
            raise ValueError("Do not pass branch_id when create_branch=true.")

        def conflict(reason):
            latest, latest_colors = PaletteService.get_latest_palette_snapshot(
                palette_id, session, branch_id=saveSchema.branch_id)
            if latest is None:
                latest, latest_colors = PaletteService.get_latest_palette_snapshot(palette_id, session)
            base = session.get(Palette_Snapshot, saveSchema.parent_snapshot_id) if saveSchema.parent_snapshot_id else None
            if base and base.palette_id != palette_id:
                base = None
            base_colors = PaletteService.get_snapshot_state(base, session) if base else []
            def state(snapshot, colors):
                if not snapshot:
                    return None
                return {"id": snapshot.id, "branch_id": snapshot.branch_id,
                        "created_at": snapshot.created_at.isoformat(), "comment": snapshot.comment,
                        "palette_colors": [{"hex": c.hex, "label": c.label or None} for c in colors]}
            raise HTTPException(409, detail={
                "code": "palette_conflict", "reason": reason,
                "base": state(base, base_colors), "latest": state(latest, latest_colors),
                "mine": [{"hex": c.hex, "label": c.label or None} for c in saveSchema.palette_colors],
                "mine_changes": changed_colors(base_colors, saveSchema.palette_colors) if base else None,
                "latest_changes": changed_colors(base_colors, latest_colors) if base else None,
            })

        if saveSchema.parent_snapshot_id is None:
            conflict("missing_base")

        target_branch_id = saveSchema.branch_id
        if target_branch_id is not None:
            branch = PaletteService.get_palette_branch(
                palette_id, target_branch_id, session
            )
            if not branch:
                conflict("branch_deleted")
            if branch.merged_at:
                conflict("branch_merged")

        latest_target_snapshot, _ = PaletteService.get_latest_palette_snapshot(
            palette_id, session, branch_id=target_branch_id
        )

        if saveSchema.parent_snapshot_id:
            prev_snapshot = session.exec(
                select(Palette_Snapshot).where(
                    Palette_Snapshot.id == saveSchema.parent_snapshot_id,
                    Palette_Snapshot.palette_id == palette_id,
                )
            ).first()
            if not prev_snapshot:
                conflict("base_deleted")
        else:
            if saveSchema.create_branch:
                # Always branch from the latest main snapshot when no explicit parent is given.
                # Using include_all_branches=True here would pick whichever snapshot was
                # created most recently across all branches, which could be a branch snapshot
                # — creating a dangling parent reference that breaks branch deletion later.
                prev_snapshot, _ = PaletteService.get_latest_palette_snapshot(
                    palette_id,
                    session,
                    branch_id=None,
                )
            else:
                prev_snapshot = latest_target_snapshot

        if not prev_snapshot:
            raise ValueError("Palette has no previous snapshot to save upon.")

        if saveSchema.create_branch:
            new_branch = PaletteService.create_palette_branch(
                palette_id,
                session,
                saveSchema.branch_title,
            )
            target_branch_id = new_branch.id
        else:
            if prev_snapshot.branch_id != target_branch_id:
                raise ValueError(
                    "Parent snapshot belongs to another branch. To branch from that snapshot, set create_branch=true."
                )
            if (
                latest_target_snapshot
                and prev_snapshot.id != latest_target_snapshot.id
                and saveSchema.parent_snapshot_id is not None
            ):
                conflict("branch_advanced")

        prev_colors = PaletteService.get_snapshot_state(prev_snapshot, session)
        comment = (saveSchema.comment or "").strip()
        if not comment:
            comment = PaletteService._default_snapshot_comment(
                palette_id,
                target_branch_id,
                session,
            )

        new_inputs = saveSchema.palette_colors
        new_snapshot, changes_to_record = PaletteService.create_snapshot_with_changes(
            palette_id=palette_id,
            previous_snapshot=prev_snapshot,
            previous_colors=prev_colors,
            new_inputs=new_inputs,
            comment=comment,
            branch_id=target_branch_id,
            session=session,
            author=PaletteService._get_user(user_id, session).username,
        )

        session.commit()
        session.refresh(new_snapshot)
        return new_snapshot, changes_to_record

    # Merges a branch by recreating its latest state as a new main-branch snapshot.
    def merge_branch(
        palette_id: int,
        branch_id: int,
        user_id: int,
        session: SessionDep,
    ) -> tuple[Palette_Branch, Palette_Snapshot, list[Palette_Change]]:
        palette = PaletteService.get_palette(palette_id, session, user_id)
        if not palette:
            raise ValueError("Palette not found.")
        if palette.project_id is not None:
            ProjectService.require(palette.project_id, user_id, session, "edit_palettes")
        elif palette.user_id != user_id:
            raise PermissionError("You do not have permission to modify this palette.")

        branch = PaletteService.get_palette_branch(palette_id, branch_id, session)
        if not branch:
            raise ValueError("Branch not found for this palette.")
        if branch.merged_at:
            raise ValueError("This branch has already been merged.")

        branch_snapshot, branch_colors = PaletteService.get_latest_palette_snapshot(
            palette_id, session, branch_id=branch_id
        )
        if not branch_snapshot:
            raise ValueError("Cannot merge a branch without snapshots.")

        main_snapshot, main_colors = PaletteService.get_latest_palette_snapshot(
            palette_id, session, branch_id=None
        )
        if not main_snapshot:
            raise ValueError("Main branch has no snapshot to merge into.")

        merge_snapshot, recorded_changes = PaletteService.create_snapshot_with_changes(
            palette_id=palette_id,
            previous_snapshot=main_snapshot,
            previous_colors=main_colors,
            new_inputs=branch_colors,
            comment=f"Merge branch '{branch.title}'",
            branch_id=None,
            session=session,
            author=PaletteService._get_user(user_id, session).username,
        )

        branch.merged_at = datetime.now(timezone.utc)
        session.add(branch)
        session.commit()
        session.refresh(branch)
        session.refresh(merge_snapshot)
        return branch, merge_snapshot, recorded_changes

    @staticmethod
    def delete_palette(
        palette_id: int,
        user_id: int,
        session: SessionDep,
    ):
        palette = PaletteService.get_palette(palette_id, session, user_id)
        if not palette:
            raise ValueError("Palette not found.")
        if palette.project_id is not None:
            ProjectService.require(palette.project_id, user_id, session, "remove_palettes", lock=True)
        elif palette.user_id != user_id:
            raise PermissionError("Only the palette creator can delete this palette.")

        branch_ids = session.exec(
            select(Palette_Branch.id).where(Palette_Branch.palette_id == palette_id)
        ).all()
        deleted_branches = len(branch_ids)

        snapshot_ids = session.exec(
            select(Palette_Snapshot.id).where(Palette_Snapshot.palette_id == palette_id)
        ).all()
        deleted_snapshots, deleted_colors, deleted_changes = (
            PaletteService._delete_snapshots_and_related(snapshot_ids, session)
        )

        session.exec(delete(Palette_Branch).where(Palette_Branch.palette_id == palette_id))
        session.delete(palette)
        session.commit()

        return {
            "palette_id": palette_id,
            "deleted_branches": deleted_branches,
            "deleted_snapshots": deleted_snapshots,
            "deleted_colors": deleted_colors,
            "deleted_changes": deleted_changes,
        }

    @staticmethod
    def delete_branch(
        palette_id: int,
        branch_id: int,
        user_id: int,
        session: SessionDep,
    ):
        PaletteService._assert_palette_owner(palette_id, user_id, session)

        branch = PaletteService.get_palette_branch(palette_id, branch_id, session)
        if not branch:
            raise ValueError("Branch not found for this palette.")
        if branch.merged_at:
            raise ValueError("Merged branches cannot be deleted.")

        snapshot_ids = session.exec(
            select(Palette_Snapshot.id).where(
                Palette_Snapshot.palette_id == palette_id,
                Palette_Snapshot.branch_id == branch_id,
            )
        ).all()

        # Guard against FK violations: if any snapshot outside this branch has a
        # parent_snapshot_id pointing into this branch's snapshots, deletion would
        # fail at the DB level. This can happen if a branch was accidentally forked
        # from a branch snapshot instead of a main snapshot.
        if snapshot_ids:
            dependent = session.exec(
                select(Palette_Snapshot.id).where(
                    Palette_Snapshot.parent_snapshot_id.in_(snapshot_ids),
                    Palette_Snapshot.branch_id != branch_id,
                )
            ).first()
            if dependent:
                raise ValueError(
                    "Cannot delete this branch: one or more of its snapshots are "
                    "referenced as a parent by snapshots in another branch. "
                    "Delete the dependent branch first."
                )

        deleted_snapshots, deleted_colors, deleted_changes = (
            PaletteService._delete_snapshots_and_related(snapshot_ids, session)
        )

        session.delete(branch)
        session.commit()

        return {
            "palette_id": palette_id,
            "branch_id": branch_id,
            "deleted_snapshots": deleted_snapshots,
            "deleted_colors": deleted_colors,
            "deleted_changes": deleted_changes,
        }

    @staticmethod
    def revert_branch_to_snapshot(
        palette_id: int,
        branch_id: int,
        snapshot_id: int,
        user_id: int,
        session: SessionDep,
    ):
        PaletteService._assert_palette_owner(palette_id, user_id, session)

        branch = PaletteService.get_palette_branch(palette_id, branch_id, session)
        if not branch:
            raise ValueError("Branch not found for this palette.")
        if branch.merged_at:
            raise ValueError("Merged branches cannot be reverted.")

        branch_snapshots = session.exec(
            select(Palette_Snapshot)
            .where(
                Palette_Snapshot.palette_id == palette_id,
                Palette_Snapshot.branch_id == branch_id,
            )
            .order_by(desc(Palette_Snapshot.created_at), desc(Palette_Snapshot.id))
        ).all()

        if not branch_snapshots:
            raise ValueError("Branch has no snapshots to revert.")

        ordered_ids = [s.id for s in branch_snapshots]
        if snapshot_id not in ordered_ids:
            raise ValueError("Selected snapshot does not belong to this branch.")

        target_index = ordered_ids.index(snapshot_id)
        to_delete_ids = ordered_ids[:target_index]

        deleted_snapshots, deleted_colors, deleted_changes = (
            PaletteService._delete_snapshots_and_related(to_delete_ids, session)
        )

        session.commit()

        return {
            "palette_id": palette_id,
            "branch_id": branch_id,
            "target_snapshot_id": snapshot_id,
            "latest_snapshot_id": snapshot_id,
            "deleted_snapshots": deleted_snapshots,
            "deleted_colors": deleted_colors,
            "deleted_changes": deleted_changes,
        }

    @staticmethod
    def revert_main_to_snapshot(
        palette_id: int,
        snapshot_id: int,
        user_id: int,
        session: SessionDep,
    ):
        PaletteService._assert_palette_owner(palette_id, user_id, session)

        main_snapshots = session.exec(
            select(Palette_Snapshot)
            .where(
                Palette_Snapshot.palette_id == palette_id,
                Palette_Snapshot.branch_id.is_(None),
            )
            .order_by(desc(Palette_Snapshot.created_at), desc(Palette_Snapshot.id))
        ).all()

        if not main_snapshots:
            raise ValueError("No main snapshots found.")

        ordered_ids = [s.id for s in main_snapshots]
        if snapshot_id not in ordered_ids:
            raise ValueError("Selected snapshot does not belong to main.")

        target_index = ordered_ids.index(snapshot_id)
        to_delete_ids = set(ordered_ids[:target_index])

        if not to_delete_ids:
            raise ValueError("No snapshots to delete — this is already the latest.")

        branches = session.exec(
            select(Palette_Branch).where(Palette_Branch.palette_id == palette_id)
        ).all()

        total_deleted_snapshots = 0
        total_deleted_colors = 0
        total_deleted_changes = 0
        deleted_branches = 0

        for branch in branches:
            branch_snaps = session.exec(
                select(Palette_Snapshot)
                .where(
                    Palette_Snapshot.palette_id == palette_id,
                    Palette_Snapshot.branch_id == branch.id,
                )
                .order_by(Palette_Snapshot.created_at, Palette_Snapshot.id)
            ).all()

            if not branch_snaps:
                continue

            first_snap = branch_snaps[0]

            if first_snap.parent_snapshot_id in to_delete_ids:
                # Branch forks from a deleted main snapshot — remove it entirely
                snap_ids = [s.id for s in branch_snaps]
                ds, dc, dch = PaletteService._delete_snapshots_and_related(snap_ids, session)
                total_deleted_snapshots += ds
                total_deleted_colors += dc
                total_deleted_changes += dch
                session.delete(branch)
                deleted_branches += 1
            elif branch.merged_at and any(
                s.comment == f"Merge branch '{branch.title}'" and s.id in to_delete_ids
                for s in main_snapshots
            ):
                # Branch was merged by a commit being deleted — unmerge it
                branch.merged_at = None
                session.add(branch)

        ds, dc, dch = PaletteService._delete_snapshots_and_related(list(to_delete_ids), session)
        total_deleted_snapshots += ds
        total_deleted_colors += dc
        total_deleted_changes += dch

        session.commit()

        return {
            "palette_id": palette_id,
            "target_snapshot_id": snapshot_id,
            "latest_snapshot_id": snapshot_id,
            "deleted_snapshots": total_deleted_snapshots,
            "deleted_branches": deleted_branches,
            "deleted_colors": total_deleted_colors,
            "deleted_changes": total_deleted_changes,
        }

import json
from typing import Dict, Iterable, List, Optional, Tuple, Union, Any, Mapping

from ..graphql_handler import MondayGraphQL
from ..query_templates import (
    get_boards_query,
    get_board_by_id_query,
    get_board_items_query,
    get_columns_by_board_query,
    get_column_revision_query,
    get_dropdown_label_catalogs_query,
    update_dropdown_column_settings_query,
)
from ..types import MondayApiResponse, Item, BoardKind, BoardState, BoardsOrderBy, Operator, ItemsOrderByDirection
from ..utils import sleep_according_to_complexity, construct_updated_at_query_params
from ..constants import DEFAULT_PAGE_LIMIT_BOARDS, DEFAULT_PAGE_LIMIT_ITEMS


def is_cursor_expired_error(error: Exception) -> bool:
    """Check if the exception is a CursorExpiredError."""
    return "CursorExpiredError" in str(error)


class BoardModule:
    def __init__(self, graphql_client: MondayGraphQL):
        self.client = graphql_client

    def fetch_boards(
        self,
        limit: Optional[int] = DEFAULT_PAGE_LIMIT_BOARDS,
        page: Optional[int] = None,
        ids: Optional[List[int]] = None,
        board_kind: Optional[BoardKind] = None,
        state: Optional[BoardState] = None,
        order_by: Optional[BoardsOrderBy] = None,
    ) -> MondayApiResponse:
        query = get_boards_query(ids=ids, limit=limit, page=page, board_kind=board_kind, state=state, order_by=order_by)
        return self.client.execute(query)

    def fetch_boards_by_id(self, board_id: Union[int, str]) -> MondayApiResponse:
        query = get_board_by_id_query(board_id)
        return self.client.execute(query)

    def fetch_all_items_by_board_id(
        self,
        board_id: Union[int, str],
        query_params: Optional[Mapping[str, Any]] = None,
        limit: Optional[int] = DEFAULT_PAGE_LIMIT_ITEMS,
        is_large_board: bool = False,
    ) -> List[Item]:
        """
        Fetches all items from a board by board ID, includes paginating
        todo: add support for multiple board IDs
        """
        if is_large_board:
            return self._fetch_all_items_large_board(board_id, query_params, limit)
        return self._fetch_all_items(board_id, query_params, limit)

    def _fetch_all_items(
        self,
        board_id: Union[int, str],
        query_params: Optional[Mapping[str, Any]] = None,
        limit: Optional[int] = DEFAULT_PAGE_LIMIT_ITEMS,
    ) -> List[Item]:
        """Internal method for standard item fetching with pagination."""
        items: List[Item] = []
        cursor = None

        while True:
            query = get_board_items_query(board_id, query_params=query_params, cursor=cursor, limit=limit)
            response = self.client.execute(query)
            items_page = response.data.boards[0].items_page if cursor is None else response.data.next_items_page

            items.extend(items_page.items)
            complexity = response.data.complexity.query
            cursor = items_page.cursor

            if cursor:
                sleep_according_to_complexity(complexity)
            else:
                break

        return items

    def _fetch_all_items_large_board(
        self,
        board_id: Union[int, str],
        query_params: Optional[Mapping[str, Any]] = None,
        limit: Optional[int] = DEFAULT_PAGE_LIMIT_ITEMS,
    ) -> List[Item]:
        """
        Fetches all items from a board by board ID, with cursor expiration handling.
        Uses updated_at tracking to recover from CursorExpiredError and continue fetching.
        Suitable for large boards where cursor might expire during pagination.

        When a cursor expires, the function rebuilds the query using the last known
        updated_at timestamp to continue from where it left off.

        Note: Custom order_by in query_params is not supported. This function always
        orders by __last_updated__ ascending to ensure correct cursor recovery.
        """
        items: List[Item] = []
        seen_item_ids: set = set()
        cursor = None
        last_updated_at: Optional[str] = None
        last_updated_at_to_use = None
        page = 0
        while True:
            # Build query params with updated_at filter if recovering from cursor expiration
            print(f"Fetching page {page} with cursor: {cursor} and last_updated_at: {last_updated_at_to_use}")
            effective_query_params = self._merge_query_params_with_updated_at(query_params, last_updated_at_to_use)
            last_updated_at_to_use = None
            try:
                query = get_board_items_query(board_id, query_params=effective_query_params, cursor=cursor, limit=limit)
                response = self.client.execute(query)
                items_page = response.data.boards[0].items_page if cursor is None else response.data.next_items_page

                # Track the last updated_at for potential recovery
                if items_page.items:
                    last_updated_at = items_page.items[-1].updated_at

                for item in items_page.items:
                    if item.id not in seen_item_ids:
                        seen_item_ids.add(item.id)
                        items.append(item)

                complexity = response.data.complexity.query
                cursor = items_page.cursor
                if not cursor:
                    break
                sleep_according_to_complexity(complexity)
                page += 1

            except Exception as e:
                if is_cursor_expired_error(e):
                    print(f"Cursor expired - resetting cursor and using updated_at filter to continue")
                    cursor = None
                    last_updated_at_to_use = last_updated_at
                    continue
                raise e

        return items

    def _merge_query_params_with_updated_at(
        self,
        query_params: Optional[Mapping[str, Any]],
        updated_after: Optional[str],
    ) -> Mapping[str, Any]:
        """
        Merges existing query_params with an updated_at filter and order_by clause.
        Always includes order_by to sort by updated_at ascending.
        If updated_after is provided, adds a filter to fetch items updated after that timestamp.

        Note: If updated_after is provided, any existing rules with GREATER_THAN_OR_EQUALS
        on __last_updated__ will be removed to avoid conflicting filters.
        """
        merged_params = dict(query_params) if query_params else {}
        merged_params["order_by"] = [{"column_id": "__last_updated__", "direction": ItemsOrderByDirection.ASC}]

        if updated_after is not None:
            # Remove existing greater-than rules on __last_updated__ to avoid conflicts
            existing_rules = list(merged_params.get("rules", []))
            filtered_rules = [
                rule for rule in existing_rules
                if not self._is_last_updated_greater_than_rule(rule)
            ]

            updated_at_rule = {
                "column_id": "__last_updated__",
                "compare_value": ["EXACT", updated_after],
                "operator": Operator.GREATER_THAN_OR_EQUALS,
                "compare_attribute": "UPDATED_AT",
            }
            filtered_rules.append(updated_at_rule)
            merged_params["rules"] = filtered_rules

        return merged_params

    def _is_last_updated_greater_than_rule(self, rule: Mapping[str, Any]) -> bool:
        """
        Check if a rule is a greater-than or greater-than-or-equals filter on __last_updated__.
        """
        if rule.get("column_id") != "__last_updated__":
            return False
        operator = rule.get("operator")
        # Handle both enum and string values
        if isinstance(operator, Operator):
            return operator == Operator.GREATER_THAN_OR_EQUALS
        return operator == Operator.GREATER_THAN_OR_EQUALS.value

    def fetch_item_by_board_id_by_update_date(
        self,
        board_id: Union[int, str],
        updated_after: str,
        updated_before: str,
        limit: Optional[int] = DEFAULT_PAGE_LIMIT_ITEMS,
        is_large_board: bool = False,
    ) -> List[Item]:
        """
        Fetches items from a board by board ID by update date, useful for incremental fetching
        todo: add type hints for updated_after and updated_before and validate them
        """
        if not updated_after and not updated_before:
            raise ValueError(
                "Either updated_after or updated_before must be provided when fetching items by update date"
            )
        query_params = construct_updated_at_query_params(updated_after, updated_before)
        return self.fetch_all_items_by_board_id(board_id, query_params=query_params, limit=limit, is_large_board=is_large_board)

    def fetch_columns_by_board_id(self, board_id: Union[int, str]) -> MondayApiResponse:
        query = get_columns_by_board_query(board_id)
        return self.client.execute(query)

    def fetch_dropdown_label_catalogs(
        self,
        board_id: Union[int, str],
        column_ids: List[str],
    ) -> Dict[str, Dict[int, str]]:
        """Return ``{column_id: {label_id: label_name}}`` for each dropdown column.

        Parses each column's ``settings_str`` to extract the label catalog.
        Handles both Monday schema generations:
          - new: ``settings.labels`` is a list ``[{"id": 1, "name": "Foo"}, ...]``
          - old: ``settings.labels`` is a dict ``{"1": "Foo", ...}``

        Columns whose ``settings_str`` is missing or fails to parse map to an
        empty dict.
        """
        out: Dict[str, Dict[int, str]] = {cid: {} for cid in column_ids}
        if not column_ids:
            return out
        query = get_dropdown_label_catalogs_query(board_id, column_ids)
        response = self.client.execute(query)
        boards = response.data.boards or []
        if not boards:
            return out
        for col in boards[0].columns or []:
            cid = col.id
            if cid not in out:
                continue
            raw = col.settings_str or "{}"
            try:
                settings = json.loads(raw)
            except json.JSONDecodeError:
                continue
            labels = settings.get("labels")
            id_to_name: Dict[int, str] = {}
            if isinstance(labels, list):
                for lab in labels:
                    if not isinstance(lab, dict):
                        continue
                    raw_id = lab.get("id")
                    if raw_id is None:
                        continue
                    try:
                        lid = int(raw_id)
                    except (TypeError, ValueError):
                        continue
                    name = lab.get("name")
                    if isinstance(name, str) and name:
                        id_to_name[lid] = name
            elif isinstance(labels, dict):
                for k, v in labels.items():
                    try:
                        lid = int(k)
                    except (TypeError, ValueError):
                        continue
                    if isinstance(v, str) and v:
                        id_to_name[lid] = v
            out[cid] = id_to_name
        return out

    def fetch_column_revision(self, board_id: Union[int, str], column_id: str) -> str:
        """Return the current ``revision`` token for a column.

        The revision rotates on every ``update_dropdown_column`` mutation, so
        fetch fresh immediately before each write rather than caching.
        """
        query = get_column_revision_query(board_id, column_id)
        response = self.client.execute(query)
        boards = response.data.boards or []
        if not boards:
            raise RuntimeError(f"board {board_id} not visible")
        for col in boards[0].columns or []:
            if col.id == column_id:
                if col.revision is None:
                    raise RuntimeError(f"column {column_id} returned no revision field")
                return str(col.revision)
        raise RuntimeError(f"column {column_id} not found on board {board_id}")

    def update_dropdown_column_settings(
        self,
        board_id: Union[int, str],
        column_id: str,
        labels: List[dict],
        revision: str,
    ) -> str:
        """Full-replace the dropdown column's ``settings.labels`` array.

        ``labels`` is the FULL desired label set. Each entry is either:
          - ``{"id": <int>, "label": "<name>"}`` to keep an existing label, or
          - ``{"label": "<name>"}`` to create a new label.

        Labels present in the column but omitted from ``labels`` are deleted
        and any items still referencing them are orphaned. To add labels
        without deleting, fetch the current catalog first, build a labels
        list that includes every existing label plus the new ones, then call
        this method — or use :meth:`pre_create_dropdown_labels` which handles
        that pattern.

        Returns the new revision token issued by the server. Pass this back
        on the next mutation, or re-fetch via :meth:`fetch_column_revision`.
        """
        query = update_dropdown_column_settings_query(board_id, column_id, labels, revision)
        response = self.client.execute(query)
        raw = response.response_data or {}
        result = (raw.get("data") or {}).get("update_dropdown_column") or {}
        new_revision = result.get("revision")
        if new_revision is None:
            raise RuntimeError(
                f"update_dropdown_column for board={board_id} column={column_id} "
                f"returned no revision: {raw}"
            )
        return str(new_revision)

    def pre_create_dropdown_labels(
        self,
        board_id: Union[int, str],
        column_id: str,
        catalog: Dict[int, str],
        new_label_names: Iterable[str],
    ) -> Tuple[Dict[int, str], str]:
        """Append new labels to a dropdown column and return the refreshed catalog.

        Chains :meth:`fetch_column_revision` →
        :meth:`update_dropdown_column_settings` → :meth:`fetch_dropdown_label_catalogs`
        and validates that every requested label name appears in the
        re-fetched catalog (catches silent server-side deduping / rejection).

        ``catalog`` is the current ``{label_id: label_name}`` map, typically
        obtained from :meth:`fetch_dropdown_label_catalogs`. ``new_label_names``
        is the iterable of new names to append (label ids are server-assigned).

        Returns ``(new_catalog, new_revision)``. Raises ``RuntimeError`` if
        any requested name is still absent after the round-trip.
        """
        new_names = list(new_label_names)
        labels_input: List[dict] = [
            {"id": int(lid), "label": name} for lid, name in catalog.items()
        ]
        for new_name in new_names:
            labels_input.append({"label": new_name})

        revision = self.fetch_column_revision(board_id, column_id)
        new_revision = self.update_dropdown_column_settings(
            board_id, column_id, labels_input, revision
        )
        catalogs = self.fetch_dropdown_label_catalogs(board_id, [column_id])
        new_catalog = catalogs.get(column_id, {})
        existing_names = set(new_catalog.values())
        still_missing = sorted(n for n in new_names if n not in existing_names)
        if still_missing:
            raise RuntimeError(
                f"pre_create_dropdown_labels failed to materialize "
                f"{len(still_missing)} label(s) on board={board_id} "
                f"column={column_id}: {still_missing}"
            )
        return new_catalog, new_revision

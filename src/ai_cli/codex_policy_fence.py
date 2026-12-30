"""Serialize policy updates and turn admission for one owned Codex thread.

This is not an ingress boundary. Its caller must exclusively mediate all access to
the engine, authenticate the connection and owner, and provide genuine readbacks.
An uncertain mutation poisons the fence; recovery must establish a new owner and
attest a new policy rather than reuse this instance.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from copy import deepcopy
from typing import Any, TypeVar

from .codex_policy_readback import PolicyReadback

T = TypeVar("T")
Readback = tuple[dict[str, Any], dict[str, Any], dict[str, Any]]


class PolicyFenceError(RuntimeError):
    """Ownership, policy, or admission could not be established."""


class PolicyFence:
    """One process-local admission lock and generation for an attested thread."""

    def __init__(self, policy: PolicyReadback, owner_is_live: Callable[[], bool]) -> None:
        self._policy = policy
        self._owner_is_live = owner_is_live
        self._lock = asyncio.Lock()
        self._generation = 0
        self._valid = True
        self._poison_reason: str | None = None

    @property
    def generation(self) -> int:
        return self._generation

    @property
    def poison_reason(self) -> str | None:
        return self._poison_reason

    def invalidate(self, reason: str = "session owner disconnected; restart this session") -> None:
        """Revoke this owner; a new fence requires an independent attestation."""
        self._valid = False
        if self._poison_reason is None:
            self._poison_reason = reason

    def _poison(self, reason: str) -> None:
        self._valid = False
        if self._poison_reason is None:
            self._poison_reason = reason

    def _check_owner(self, generation: int) -> None:
        if not self._valid or type(generation) is not int or generation != self._generation:
            raise PolicyFenceError("policy generation is stale or unavailable")
        try:
            live = self._owner_is_live()
        except Exception as exc:
            self._poison("owner proof unavailable; restart this session")
            raise PolicyFenceError("owner proof unavailable") from exc
        if live is not True:
            self._poison("owner proof unavailable; restart this session")
            raise PolicyFenceError("owner proof unavailable")

    async def _attest(self, read: Callable[[], Awaitable[Readback]]) -> Readback:
        try:
            response, config, overrides = await read()
            if not self._policy.matches(response, config, overrides):
                self._poison("permission policy changed since launch; restart this session")
                raise PolicyFenceError("effective policy changed")
        except PolicyFenceError:
            raise
        except BaseException as exc:
            self._poison(f"policy attestation failed ({exc}); restart this session")
            raise
        return response, config, overrides

    async def owner_turn(
        self,
        generation: int,
        params: dict[str, Any],
        read: Callable[[], Awaitable[Readback]],
        submit: Callable[[dict[str, Any]], Awaitable[T]],
    ) -> T:
        """Attest and submit while holding the same lock as settings updates."""
        return await self._admit(generation, params, self._policy.allows_turn, read, submit)

    async def owner_queue_start(
        self,
        generation: int,
        params: dict[str, Any],
        read: Callable[[], Awaitable[Readback]],
        submit: Callable[[dict[str, Any]], Awaitable[T]],
    ) -> T:
        """Start a queued submission only under the same attested turn policy."""

        return await self._admit(generation, params, self._policy.allows_queue_start, read, submit)

    async def _admit(
        self,
        generation: int,
        params: dict[str, Any],
        valid: Callable[[object], bool],
        read: Callable[[], Awaitable[Readback]],
        submit: Callable[[dict[str, Any]], Awaitable[T]],
    ) -> T:
        async with self._lock:
            self._check_owner(generation)
            admitted = deepcopy(params)
            if not valid(admitted):
                raise PolicyFenceError("turn changes or cannot prove the attested policy")
            await self._attest(read)
            self._check_owner(generation)
            try:
                return await submit(admitted)
            except BaseException:
                self._poison("turn submission failed after attestation; restart this session")
                raise

    async def owner_settings(
        self,
        generation: int,
        request: dict[str, Any],
        read: Callable[[], Awaitable[Readback]],
        apply: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> int:
        """Advance only after a correlated acknowledgement and independent readback.

        ``apply`` must correlate a successful engine acknowledgement to this
        request and raise on an RPC error or an uncertain outcome.
        """
        async with self._lock:
            self._check_owner(generation)
            admitted = deepcopy(request)
            if not self._policy.allows_settings(admitted):
                raise PolicyFenceError("settings request cannot be verified")
            await self._attest(read)
            self._check_owner(generation)
            try:
                await apply(deepcopy(admitted))
                response, config, overrides = await read()
                notification = {
                    "threadId": response.get("thread", {}).get("id"),
                    "threadSettings": {
                        "cwd": response.get("cwd"),
                        "approvalPolicy": response.get("approvalPolicy"),
                        "approvalsReviewer": response.get("approvalsReviewer"),
                        "sandboxPolicy": response.get("sandbox"),
                        "activePermissionProfile": response.get("activePermissionProfile"),
                    },
                }
                updated = self._policy.after_settings(admitted, notification, config)
                if not updated.matches(response, config, overrides):
                    msg = "updated policy could not be attested; restart this session"
                    self._poison(msg)
                    raise PolicyFenceError(msg)
                self._check_owner(generation)
            except PolicyFenceError:
                raise
            except BaseException as exc:
                self._poison(f"settings update attestation failed ({exc}); restart this session")
                raise
            self._policy = updated
            self._generation += 1
            return self._generation

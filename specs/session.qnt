// session.qnt — formal spec for server-side sessions (issue #237).
//
// Before this rung a session cookie was trusted until its ``exp``: nothing could
// revoke it, and nothing recorded that it existed. The model mirrors the
// authenticator's decision plus the store's answer:
//
//   - the cookie carries ``sub`` / ``exp`` and (additively) ``sid``. A cookie
//     that will not decrypt, or whose ``exp`` has passed, is Invalid — the bound
//     is the token's, not the browser's.
//   - with **no** store the cookie is the whole credential, so a ``sid``-less
//     cookie authenticates exactly as it used to (the stateless posture).
//   - with a store the row named by ``sid`` is the revocation source of truth: a
//     missing ``sid``, an unknown row, a revoked row, an expired row, or a row
//     minted before the user's ``password_changed_at`` is Invalid.
//
// Laws:
//   - absentIsNotInvalid: no cookie is Absent, not Invalid.
//   - aValidSessionAuthenticates: a live row plus a live cookie is Authenticated.
//   - aStoreMakesRevocationImmediate: the same cookie flips to Invalid the
//     moment its row is revoked — no waiting for ``exp``.
//   - aDeadRowIsInvalid: revoked / expired / missing rows and a missing sid are
//     all Invalid once a store is configured (fail-closed).
//   - aPasswordChangeInvalidatesEarlierSessions: one comparison, not a bulk
//     revoke, and it survives a lost write.
//   - aCookieWithoutSidAuthenticatesOnlyWithoutAStore: the upgrade is additive
//     for the stateless posture and conservative for the stored one.
//   - revokeAllKeepsTheActingSession: "log out everywhere" spares the caller.
//   - touchIsAtMostOncePerInterval: ``last_seen_at`` is not a per-request write.
//   - theCookieStaysTheHardCap: a row can only shorten a session, never extend
//     it past the cookie's ``exp``.
//   - aRefreshCannotResurrectARevokedSession: renewal mints a new session, so it
//     applies the same liveness rules — otherwise revocation would hold only
//     until the next renewal, and a dead cookie would rotate into a live id.

module session {
  // The authentication classification, mirroring AuthResult.
  type Class = Absent | Invalid | Authenticated

  // What the store answers for a ``sid``.
  type RowState = Live | Missing | Revoked | Expired | StalePassword

  // "Now", in seconds since the epoch, and the write interval for last-seen.
  pure val now: int = 1000
  pure val touchInterval: int = 60

  // The store's verdict for one session id.
  pure def stateOf(sid: str): RowState =
    if (sid == "live") Live
    else if (sid == "revoked") Revoked
    else if (sid == "expired") Expired
    else if (sid == "rotated") StalePassword
    else Missing

  // The classification of one request. No credential and a forged one are the
  // two degenerate cases; everything else is a cookie carrying an expiry and
  // the ``sid`` claim ("" when the cookie predates this rung).
  pure def classifyAbsent(hasStore: bool): Class = Absent

  pure def classifyForged(hasStore: bool): Class = Invalid

  pure def classifyCookie(sid: str, expAt: int, hasStore: bool): Class =
    if (now >= expAt) Invalid
    else if (not(hasStore)) Authenticated
    else if (sid == "") Invalid                // nothing could revoke it
    else if (stateOf(sid) == Live) Authenticated
    else Invalid

  // The password-change cutoff: a session minted strictly before the change.
  pure def predatesPasswordChange(mintedAt: int, changedAt: int): bool =
    mintedAt < changedAt

  pure def classifyMinted(mintedAt: int, changedAt: int): Class =
    if (predatesPasswordChange(mintedAt, changedAt)) Invalid
    else classifyCookie("live", now + 600, true)

  // "Log out everywhere": every session of the principal except the actor's.
  pure def revokeAll(targets: Set[str], actingSid: str): Set[str] =
    targets.exclude(Set(actingSid))

  // Renewal. ``/oauth/refresh`` mints a *new* session from the presented cookie,
  // so it must ask the store the same question authentication asks: a revoked,
  // expired, pre-password-change or ``sid``-less cookie renews into nothing.
  pure def classifyRefresh(sid: str, expAt: int, hasStore: bool): Class =
    classifyCookie(sid, expAt, hasStore)

  pure def refreshable(sid: str, expAt: int): bool =
    classifyRefresh(sid, expAt, true) == Authenticated

  // Should this request rewrite last_seen_at?
  pure def shouldTouch(lastSeen: int, at: int): bool =
    at - lastSeen >= touchInterval

  // ------------------------------------------------------------------
  // Invariants
  // ------------------------------------------------------------------

  pure def absentIsNotInvalid: bool =
    all {
      classifyAbsent(true) == Absent,
      classifyAbsent(false) == Absent,
      classifyForged(true) == Invalid,
    }

  pure def aValidSessionAuthenticates: bool =
    all {
      classifyCookie("live", now + 600, true) == Authenticated,
      classifyCookie("live", now + 600, false) == Authenticated,
    }

  pure def aStoreMakesRevocationImmediate: bool =
    all {
      classifyCookie("live", now + 600, true) == Authenticated,
      classifyCookie("revoked", now + 600, true) == Invalid,
    }

  pure def aDeadRowIsInvalid: bool =
    all {
      classifyCookie("revoked", now + 600, true) == Invalid,
      classifyCookie("expired", now + 600, true) == Invalid,
      classifyCookie("ghost", now + 600, true) == Invalid,
      classifyCookie("", now + 600, true) == Invalid,
      classifyCookie("live", now - 1, true) == Invalid,
    }

  pure def aPasswordChangeInvalidatesEarlierSessions: bool =
    all {
      classifyMinted(now - 3600, now) == Invalid,
      classifyMinted(now, now) == Authenticated,
      classifyMinted(now + 1, now) == Authenticated,
      predatesPasswordChange(now, now) == false,
    }

  pure def aCookieWithoutSidAuthenticatesOnlyWithoutAStore: bool =
    all {
      classifyCookie("", now + 600, false) == Authenticated,
      classifyCookie("", now + 600, true) == Invalid,
    }

  pure def revokeAllKeepsTheActingSession: bool =
    all {
      revokeAll(Set("a", "b", "c"), "a") == Set("b", "c"),
      not(revokeAll(Set("a", "b"), "a").contains("a")),
      revokeAll(Set("a"), "a").size() == 0,
    }

  pure def touchIsAtMostOncePerInterval: bool =
    all {
      shouldTouch(now, now) == false,
      shouldTouch(now, now + 59) == false,
      shouldTouch(now, now + 60) == true,
      // After a touch at now+60 the next minute is quiet again.
      shouldTouch(now + 60, now + 119) == false,
    }

  pure def theCookieStaysTheHardCap: bool =
    all {
      classifyCookie("live", now - 1, true) == Invalid,
      classifyCookie("live", now - 1, false) == Invalid,
    }

  pure def aRefreshCannotResurrectARevokedSession: bool =
    all {
      refreshable("live", now + 600),
      not(refreshable("revoked", now + 600)),
      not(refreshable("expired", now + 600)),
      not(refreshable("rotated", now + 600)),
      not(refreshable("ghost", now + 600)),
      not(refreshable("", now + 600)),
      not(refreshable("live", now - 1)),
      // A refresh is only ever as good as the cookie it renews.
      classifyRefresh("revoked", now + 600, true) == Invalid,
      classifyRefresh("live", now + 600, false) == Authenticated,
    }

  // Tests

  run absentIsNotInvalidTest = {
    all {
      assert(classifyAbsent(true) == Absent),
      assert(classifyAbsent(false) == Absent),
      assert(absentIsNotInvalid),
    }
  }

  run aValidSessionAuthenticatesTest = {
    all {
      assert(classifyCookie("live", now + 600, true) == Authenticated),
      assert(aValidSessionAuthenticates),
    }
  }

  run aStoreMakesRevocationImmediateTest = {
    all {
      assert(classifyCookie("live", now + 600, true) == Authenticated),
      assert(classifyCookie("revoked", now + 600, true) == Invalid),
      assert(aStoreMakesRevocationImmediate),
    }
  }

  run aDeadRowIsInvalidTest = {
    all {
      assert(aDeadRowIsInvalid),
      assert(stateOf("expired") == Expired),
      assert(stateOf("ghost") == Missing),
    }
  }

  run aPasswordChangeInvalidatesEarlierSessionsTest = {
    all {
      assert(classifyMinted(now - 3600, now) == Invalid),
      assert(classifyMinted(now, now) == Authenticated),
      assert(aPasswordChangeInvalidatesEarlierSessions),
    }
  }

  run aCookieWithoutSidAuthenticatesOnlyWithoutAStoreTest = {
    all {
      assert(classifyCookie("", now + 600, false) == Authenticated),
      assert(classifyCookie("", now + 600, true) == Invalid),
      assert(aCookieWithoutSidAuthenticatesOnlyWithoutAStore),
    }
  }

  run revokeAllKeepsTheActingSessionTest = {
    all {
      assert(revokeAll(Set("acting", "other"), "acting") == Set("other")),
      assert(revokeAllKeepsTheActingSession),
    }
  }

  run touchIsAtMostOncePerIntervalTest = {
    all {
      assert(shouldTouch(now, now + 59) == false),
      assert(shouldTouch(now, now + 60) == true),
      assert(touchIsAtMostOncePerInterval),
      assert(aRefreshCannotResurrectARevokedSession),
    }
  }

  run aRefreshCannotResurrectARevokedSessionTest = {
    all {
      assert(refreshable("live", now + 600)),
      assert(not(refreshable("revoked", now + 600))),
      assert(aRefreshCannotResurrectARevokedSession),
    }
  }

  run theCookieStaysTheHardCapTest = {
    all {
      assert(classifyCookie("live", now, true) == Invalid),
      assert(classifyCookie("live", now + 1, true) == Authenticated),
      assert(theCookieStaysTheHardCap),
    }
  }

  run invariantsHold = {
    all {
      assert(absentIsNotInvalid),
      assert(aValidSessionAuthenticates),
      assert(aStoreMakesRevocationImmediate),
      assert(aDeadRowIsInvalid),
      assert(aPasswordChangeInvalidatesEarlierSessions),
      assert(aCookieWithoutSidAuthenticatesOnlyWithoutAStore),
      assert(revokeAllKeepsTheActingSession),
      assert(touchIsAtMostOncePerInterval),
      assert(aRefreshCannotResurrectARevokedSession),
      assert(theCookieStaysTheHardCap),
    }
  }
}

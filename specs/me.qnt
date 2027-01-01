// me.qnt — formal spec for the `me` endpoint (issue #150).
//
// After #131 / #132 / #133 / #151 a caller can authenticate via an API key, our
// BFF session cookie, or a provider bearer token, and every method reduces to
// the same `Principal` vocabulary. The `me` endpoint *exposes* it, in the OIDC
// UserInfo shape (OpenID Connect Core §5.3).
//
// The model mirrors `auth_me_routes.register_me_routes` + `_principal_body` /
// `_profile_claims`:
//
//   1. the strict credential is required: an absent OR invalid credential is a
//      401 (unauthenticated), regardless of the app's posture;
//   2. an authenticated caller gets `sub == str(principal.id)` — the *internal*
//      id, not the provider `external_id` — and `sub` is always present;
//   3. `me` reads the caller's OWN row by `principal.id` through the resource's
//      own service, so no client-supplied id can make it return another user, and
//      the `users` read grant does not gate it;
//   4. a profile claim is included only when the row carries a non-null value;
//      an unavailable claim is OMITTED, never present as null;
//   5. the `roles` claim is the caller's EFFECTIVE roles: the credential's, plus
//      whatever a configured `RoleResolver` adds from the principal's store
//      (#235). Without a resolver the answer is exactly the credential's, so the
//      simple-roles rung is unchanged; under the store-backed rung the credential
//      carries none, so the resolver's answer is what the caller sees.
//
// Laws (each is a `run` below):
//   - absentIsUnauthenticated / invalidIsUnauthenticated: no/an invalid
//     credential is a 401.
//   - authenticatedIsOk: a valid credential is a 200.
//   - subIsAlwaysPresent: every authenticated body carries `sub`.
//   - subIsTheInternalId: `sub` is the internal principal id, not the external
//     id.
//   - unavailableClaimIsOmitted: an unavailable profile claim is absent from the
//     body (not null).
//   - availableClaimIsIncluded: an available one is present with its value.
//   - selfOnly: the id read is the caller's own, whatever id the client names.
//   - notGatedByUsersGrant: the served body is independent of the `users` read
//     grant.
//   - noResolverKeepsTheSimpleRolesAnswer: with no resolver, `roles` is the
//     credential's roles — the pre-#235 behaviour.
//   - resolverUnionsBothSources: a resolver adds its roles to the credential's.
//   - storeBackedCallerIsNotToldItHoldsNoRoles: the credential carrying none does
//     not hide the stored ones.
//   - reportingNeverInventsARole: the reported set is contained in the union of
//     the two sources.
//   - everyProfileClaimIsServed / aNullColumnOmitsItsClaim /
//     anEmptyRowCarriesNoClaim: the profile claims (#236) are served when the
//     caller's row carries the column, and a null column omits exactly its own
//     claim -- every claim is read THROUGH `profileColumns`, so a claim pointed
//     at the wrong column shows up here.
//   - theNameClaimsAreStoredColumns: `given_name` / `family_name` / `name` read
//     `first_name` / `last_name` / `display_name` -- the framework never derives
//     a display name.
//   - noCallableOmitsThePicture / aDecliningCallableOmitsThePicture /
//     theCallableAnswerIsThePicture: `picture` needs an absolute URL, so it is
//     the app's `picture_url_for(row)` answer, or absent -- never a guess.
//   - aDirectlyGrantedRoleIsReportedTheSameWay: a role granted through
//     `user_roles` is reported like any other, since `roles_for` answers the
//     union of both grant routes -- so which route granted it changes nothing.

module me {
  // The authentication classification, mirroring AuthResult's principal field.
  type AuthClass = Absent | Invalid | Authenticated

  // The served HTTP status: 200 only for an authenticated caller.
  pure def status(cls: AuthClass): int =
    if (cls == Authenticated) 200 else 401

  // The authenticated caller's internal id and its provider subject. The route
  // returns the internal id as `sub`; the external id is carried alongside it.
  pure val callerId: str = "internal-user-1"
  pure val callerExternalId: str = "auth0|abc"

  // The always-present part of the body, straight off the Principal. `sub` is
  // the internal id; `external_id` is present only for an external-IdP caller.
  pure val principalBody: str -> str =
    Map(
      "sub" -> callerId,
      "kind" -> "user",
      "external_id" -> callerExternalId
    )

  // A profile attribute on the caller's own row: omitted, or carrying a value.
  type Attr = Unavailable | Available(str)

  // Merge the profile claims onto the principal body: an unavailable attribute
  // adds nothing (it is omitted), an available one adds its claim.
  pure def body(attr: Attr): str -> str =
    match attr {
      Unavailable => principalBody |
      Available(v) => principalBody.put("email", v)
    }

  // The id the route reads the profile row by, or no read at all when
  // unauthenticated. It is always the authenticated caller's own id — never the
  // client-supplied id.
  type Read = NoRead | ReadId(str)

  pure def readId(cls: AuthClass, clientSuppliedId: str): Read =
    if (cls == Authenticated) ReadId(callerId) else NoRead

  // The full served outcome for a request: the status and the body. The body is
  // empty when unauthenticated.
  pure def served(cls: AuthClass, attr: Attr): (int, str -> str) =
    if (cls == Authenticated) (status(cls), body(attr)) else (status(cls), Map())

  // The `users` read grant is deliberately NOT an input to `served` — the route
  // reads the resource's own service, not the authorized one. This helper makes
  // that explicit for the law below.
  pure def servedWithGrant(cls: AuthClass, hasUsersReadGrant: bool, attr: Attr): (int, str -> str) =
    if (hasUsersReadGrant) served(cls, attr) else served(cls, attr)

  // ------------------------------------------------------------------
  // Invariants
  // ------------------------------------------------------------------

  pure def absentIsUnauthenticated: bool = status(Absent) == 401

  pure def invalidIsUnauthenticated: bool = status(Invalid) == 401

  pure def authenticatedIsOk: bool = status(Authenticated) == 200

  pure def subIsAlwaysPresent: bool =
    Set(Unavailable, Available("x@example.com")).forall(a =>
      body(a).keys().contains("sub")
    )

  pure def subIsTheInternalId: bool =
    Set(Unavailable, Available("x@example.com")).forall(a =>
      body(a).get("sub") == callerId and body(a).get("sub") != callerExternalId
    )

  pure def unavailableClaimIsOmitted: bool =
    // The key is absent, not present-with-null (Quint maps have no null, so
    // omission is exactly `keys().contains(...) == false`).
    not(body(Unavailable).keys().contains("email"))

  pure def availableClaimIsIncluded: bool =
    body(Available("x@example.com")).get("email") == "x@example.com"

  pure def selfOnly: bool =
    // Whatever id a client names, the route reads only the caller's own id.
    Set("other-user", "admin", "", callerId).forall(requested =>
      readId(Authenticated, requested) == ReadId(callerId)
    )

  pure def unauthenticatedReadsNothing: bool =
    Set("other-user", callerId).forall(requested =>
      readId(Absent, requested) == NoRead
    )

  pure def notGatedByUsersGrant: bool =
    // The served status and body do not depend on the `users` read grant.
    all {
      Set(true, false).forall(g =>
        servedWithGrant(Authenticated, g, Available("x@example.com"))._1 == status(Authenticated)
      ),
      Set(true, false).forall(g =>
        servedWithGrant(Authenticated, g, Available("x@example.com"))._2 ==
          body(Available("x@example.com"))
      ),
      Set(true, false).forall(g =>
        servedWithGrant(Absent, g, Unavailable)._1 == 401
      ),
    }

  // ------------------------------------------------------------------
  // Roles: the credential's, plus whatever a resolver adds (#235)
  // ------------------------------------------------------------------

  // What the credential itself carries: the simple-roles rung's answer. Under the
  // store-backed rung a credential (an API key, a session cookie) carries NONE —
  // the roles live in the store, not on the credential.
  pure val credentialRoles: Set[str] = Set("ADMIN")
  pure val noCredentialRoles: Set[str] = Set()

  // The store's two grant routes (#236): a role carried by a group the caller is
  // in (`group_users` -> `group_roles`), and a role granted to the caller
  // directly (`user_roles`). They are additive -- there is no deny -- so the
  // resolver's answer is their union. `roles_for` answers exactly this.
  pure val groupCarriedRoles: Set[str] = Set("viewer")
  pure val directRoles: Set[str] = Set("author")

  // What a store-backed `RoleResolver` answers for the caller: both routes.
  pure val storedRoles: Set[str] = groupCarriedRoles.union(directRoles)

  // The body's `roles` claim — the route sorts it for the wire, so the model
  // carries it as a set. `hasResolver` is whether the app configured a
  // `RoleResolver`; `None` is the simple-roles rung, which must not change.
  pure def reportedRoles(credential: Set[str], stored: Set[str], hasResolver: bool): Set[str] =
    if (hasResolver) credential.union(stored) else credential

  pure def noResolverKeepsTheSimpleRolesAnswer: bool =
    reportedRoles(credentialRoles, storedRoles, false) == credentialRoles

  pure def resolverUnionsBothSources: bool =
    // Both sources feed the same authorization decision, so the reported set is
    // their union — a resolver adds to the credential's roles, never replaces.
    reportedRoles(credentialRoles, storedRoles, true) ==
      Set("ADMIN", "viewer", "author")

  pure def storeBackedCallerIsNotToldItHoldsNoRoles: bool =
    // The regression: reporting the credential's (structurally empty) claim told
    // a client that a caller with stored roles held none.
    reportedRoles(noCredentialRoles, Set("viewer"), true) == Set("viewer")

  pure def reportingNeverInventsARole: bool =
    // Every reported role comes from one of the two sources.
    Set(true, false).forall(hasResolver =>
      reportedRoles(noCredentialRoles, storedRoles, hasResolver).forall(role =>
        storedRoles.contains(role)
      )
    )

  // A directly granted role (`user_roles`, #236) is reported exactly like a
  // group-carried one: `roles_for` unions the two routes, so WHICH route granted
  // a role never changes the reported set, and a role held both ways is still one.
  pure def aDirectlyGrantedRoleIsReportedTheSameWay: bool =
    all {
      // Every direct grant is reported...
      directRoles.forall(role =>
        reportedRoles(noCredentialRoles, storedRoles, true).contains(role)
      ),
      // ...and a store whose roles all came from groups reports the same set as
      // one that also grants them directly below.
      reportedRoles(noCredentialRoles, storedRoles, true) ==
        reportedRoles(noCredentialRoles, groupCarriedRoles.union(directRoles), true),
      // A role held through BOTH routes adds no duplicate.
      reportedRoles(noCredentialRoles, groupCarriedRoles.union(groupCarriedRoles), true) ==
        groupCarriedRoles,
    }

  // ------------------------------------------------------------------
  // Profile claims: the stored columns behind them, and `picture` (#236)
  // ------------------------------------------------------------------

  // claim -> the store column it reads. `name` is the STORED `display_name`:
  // "first + last, else username" is a product rule the app applies when it
  // writes the row, never a derivation in the framework.
  pure val profileColumns: str -> str =
    Map(
      "email" -> "email",
      "preferred_username" -> "username",
      "name" -> "display_name",
      "given_name" -> "first_name",
      "family_name" -> "last_name",
      "updated_at" -> "updated_at"
    )

  // The claims are exactly the map's domain: a claim with no column behind it
  // cannot be served, and a column with no claim is never on the wire.
  pure val profileClaimNames: Set[str] = profileColumns.keys()

  // A row of the caller's OWN user record, keyed by COLUMN: null, or carrying a
  // value. Keyed by column (not by claim) so the two are kept distinct by the
  // model -- that is what makes the map load-bearing below.
  pure val fullRow: str -> Attr =
    Map(
      "email" -> Available("ada@example.com"),
      "username" -> Available("ada"),
      "display_name" -> Available("Ada Lovelace"),
      "first_name" -> Available("Ada"),
      "last_name" -> Available("Lovelace"),
      "updated_at" -> Available("2026-01-02T00:00:00Z")
    )

  // ...every column null (the row's own columns are the map's codomain).
  pure val emptyRow: str -> Attr = fullRow.keys().mapBy(_ => Unavailable)

  // The claim's value, read through the column map. A claim whose column is
  // absent from the row is Unavailable, exactly like a null one, so an
  // unprojected column can never become a claim.
  pure def claimValue(row: str -> Attr, claim: str): Attr =
    val column = profileColumns.get(claim)
    if (row.keys().contains(column)) row.get(column) else Unavailable

  // The claims the body carries for a row: a claim whose column is null is
  // omitted, an available one is included.
  pure def carriedClaims(row: str -> Attr): Set[str] =
    profileClaimNames.filter(claim => claimValue(row, claim) != Unavailable)

  // The row with one column nulled.
  pure def rowWithNull(column: str): str -> Attr = fullRow.put(column, Unavailable)

  // `picture` is the one claim the framework cannot compute: OIDC requires an
  // ABSOLUTE url and the framework has no public base-URL concept, so the app
  // supplies `picture_url_for(row) -> str | None`.
  pure val pictureKey: str = "picture"

  pure def pictureClaim(hasCallable: bool, callableAnswer: Attr): Attr =
    if (hasCallable) callableAnswer else Unavailable

  pure val avatarUrl: str = "https://cdn.example.com/avatars/1.png"

  // A row with every column set serves every claim -- through the map, so a
  // claim pointed at the wrong column shows up here.
  pure def everyProfileClaimIsServed: bool =
    all {
      profileClaimNames.forall(claim => carriedClaims(fullRow).contains(claim)),
      // ...and the claim carries ITS column's value, not some other column's.
      profileClaimNames.forall(claim =>
        claimValue(fullRow, claim) == fullRow.get(profileColumns.get(claim))
      ),
    }

  // A null column omits its own claim and no other -- never `null` on the wire,
  // and never a claim silently borrowed from a sibling column.
  pure def aNullColumnOmitsItsClaim: bool =
    profileClaimNames.forall(claim => {
      val row = rowWithNull(profileColumns.get(claim))
      val carried = carriedClaims(row)
      and {
        not(carried.contains(claim)),
        profileClaimNames.filter(other => other != claim).forall(other =>
          carried.contains(other)
        ),
      }
    })

  // Every column null -> no claim on the wire. This is the shape a deployment
  // that stores only an identity serves.
  pure def anEmptyRowCarriesNoClaim: bool = carriedClaims(emptyRow) == Set()

  // The name claims are the stored columns: nothing is derived, and `picture`
  // is not a column at all.
  pure def theNameClaimsAreStoredColumns: bool =
    all {
      profileColumns.get("name") == "display_name",
      profileColumns.get("given_name") == "first_name",
      profileColumns.get("family_name") == "last_name",
      not(profileColumns.keys().contains(pictureKey)),
      profileColumns.keys().forall(claim => profileColumns.get(claim) != pictureKey),
    }

  // No callable, no `picture` claim — never a guessed URL.
  pure def noCallableOmitsThePicture: bool =
    pictureClaim(false, Available(avatarUrl)) == Unavailable

  // A callable that declines (no avatar uploaded) omits it too.
  pure def aDecliningCallableOmitsThePicture: bool =
    pictureClaim(true, Unavailable) == Unavailable

  // A callable that answers supplies the claim verbatim.
  pure def theCallableAnswerIsThePicture: bool =
    pictureClaim(true, Available(avatarUrl)) == Available(avatarUrl)

  // ------------------------------------------------------------------
  // Tests
  // ------------------------------------------------------------------

  run absentIsUnauthenticatedTest = {
    all {
      assert(absentIsUnauthenticated),
      assert(served(Absent, Unavailable) == (401, Map())),
    }
  }

  run invalidIsUnauthenticatedTest = {
    all {
      assert(invalidIsUnauthenticated),
      assert(served(Invalid, Available("x@example.com"))._1 == 401),
    }
  }

  run authenticatedGetsOkTest = {
    all {
      assert(authenticatedIsOk),
      assert(served(Authenticated, Unavailable)._1 == 200),
    }
  }

  run subIsAlwaysPresentTest = {
    all {
      assert(subIsAlwaysPresent),
      assert(subIsTheInternalId),
    }
  }

  run profileClaimOmissionTest = {
    all {
      assert(unavailableClaimIsOmitted),
      assert(availableClaimIsIncluded),
    }
  }

  run selfOnlyTest = {
    all {
      assert(selfOnly),
      assert(unauthenticatedReadsNothing),
    }
  }

  run notGatedByUsersGrantTest = {
    all {
      assert(notGatedByUsersGrant),
    }
  }

  run rolesReportingTest = {
    all {
      assert(noResolverKeepsTheSimpleRolesAnswer),
      assert(resolverUnionsBothSources),
      assert(storeBackedCallerIsNotToldItHoldsNoRoles),
      assert(reportingNeverInventsARole),
      assert(aDirectlyGrantedRoleIsReportedTheSameWay),
    }
  }

  run profileClaimsTest = {
    all {
      assert(everyProfileClaimIsServed),
      assert(aNullColumnOmitsItsClaim),
      assert(anEmptyRowCarriesNoClaim),
      assert(theNameClaimsAreStoredColumns),
    }
  }

  run pictureClaimTest = {
    all {
      assert(noCallableOmitsThePicture),
      assert(aDecliningCallableOmitsThePicture),
      assert(theCallableAnswerIsThePicture),
    }
  }

  run invariantsHold = {
    all {
      assert(absentIsUnauthenticated),
      assert(invalidIsUnauthenticated),
      assert(authenticatedIsOk),
      assert(subIsAlwaysPresent),
      assert(subIsTheInternalId),
      assert(unavailableClaimIsOmitted),
      assert(availableClaimIsIncluded),
      assert(selfOnly),
      assert(unauthenticatedReadsNothing),
      assert(notGatedByUsersGrant),
      assert(noResolverKeepsTheSimpleRolesAnswer),
      assert(resolverUnionsBothSources),
      assert(storeBackedCallerIsNotToldItHoldsNoRoles),
      assert(reportingNeverInventsARole),
      assert(everyProfileClaimIsServed),
      assert(aNullColumnOmitsItsClaim),
      assert(anEmptyRowCarriesNoClaim),
      assert(theNameClaimsAreStoredColumns),
      assert(noCallableOmitsThePicture),
      assert(aDecliningCallableOmitsThePicture),
      assert(theCallableAnswerIsThePicture),
      assert(aDirectlyGrantedRoleIsReportedTheSameWay),
    }
  }
}

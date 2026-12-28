----------------------------- MODULE LiveOrder -----------------------------
(* The life of a live order: recorded, signed, sent, answered or not, and found
   again by `pmbot sync`, with crashes, lost answers, a slow exchange index, two
   syncs at once and the kill switch. TLC visits every order of events.

   It checks the design, not the Python. `[file:function]` names the code that a
   step stands for; tests/test_model.py checks that those names exist.
   When one of those functions changes, read its step here again.

   Run: python scripts/check_model.py --jar tla2tools.jar

   Left out: fills and amounts, resting orders after they are known, other tokens,
   cancels, and the exposure and cash limits. *)
EXTENDS Naturals, FiniteSets

CONSTANTS
  Orders,   \* orders on one token, each placed by a process of its own
  Syncs,    \* processes that run `sync`
  Twin,     \* TRUE: someone placed an identical order by hand at the same time
  Slow,     \* what may take longer than the waiting times:
            \* "signing" (up to storing the id, and approving an
            \* allowance), "sending" (from there), "exchange", "sync"
  Change    \* a deliberate change of the design ("none": the design as it is)

VARIABLES
  kind,     \* "buy" or "sell"
  pc,       \* where the process that places the order is
  lock,     \* who holds order.lock: an order, or "free"
  status,   \* the ledger row: "none", "submitting", "unknown", "rejected", "live" (known)
  stored,   \* the order's id is in the ledger
  linked,   \* what the row was taken to be: "none", "own", "twin"
  grace,    \* orders.unknown_grace_seconds have passed since the row was written
  missed,   \* first reading that missed it: "none", "recent", "old" (MISS_GAP_SECONDS ago)
  wire,     \* the request: "none", "sent", "lost", "answered"
  exch,     \* the exchange: "none", "accepted", "refused"
  asked,    \* the process has approved a missing allowance once
  visible,  \* the exchange's index shows the order
  sync,     \* what each sync has read and not yet written
  kill,     \* the KILL file exists
  killer,   \* the `kill` command: "off", "waiting", "confirmed"
  learned,  \* history: the ledger once held the true outcome
  blind,    \* history: an order was recorded while another's outcome was not known
  late,     \* history: a buy left after `kill` was confirmed
  unseen    \* history: a buy passed its last look while the KILL file was there

order  == <<kind, pc, status, stored, linked, grace, missed>>
world  == <<wire, exch, visible, asked>>
switch == <<kill, killer, unseen>>
vars   == <<order, lock, world, sync, switch, learned, blind, late>>

Idle       == [order |-> "none", saw |-> "nothing"]
Unresolved == {"submitting", "unknown"}   \* [trading/ledger.py:unresolved_orders]

Init ==
  /\ kind \in [Orders -> {"buy", "sell"}]
  /\ pc = [o \in Orders |-> "idle"]
  /\ lock = "free"
  /\ status = [o \in Orders |-> "none"]
  /\ stored = [o \in Orders |-> FALSE]
  /\ linked = [o \in Orders |-> "none"]
  /\ grace = [o \in Orders |-> FALSE]
  /\ missed = [o \in Orders |-> "none"]
  /\ wire = [o \in Orders |-> "none"]
  /\ exch = [o \in Orders |-> "none"]
  /\ visible = [o \in Orders |-> FALSE]
  /\ asked = [o \in Orders |-> FALSE]
  /\ sync = [s \in Syncs |-> Idle]
  /\ kill = FALSE
  /\ killer = "off"
  /\ learned = [o \in Orders |-> FALSE]
  /\ blind = FALSE
  /\ late = FALSE
  /\ unseen = FALSE

(* Storing the id refuses an order that a sync has given up, or soon may, in the same
   transaction. *)
Refused(o) ==
  /\ Change # (IF pc[o] = "approving" THEN "no_recheck_before_resend" ELSE "no_recheck_before_send")
  /\ status[o] = "rejected" \/ grace[o]

\* [trading/orders.py:_commit_live] right after that, a buy looks at the KILL file again
Killed(o) == Change # "no_kill_check_before_send" /\ kind[o] = "buy" /\ kill

(* The order can still take effect, or already has. *)
Alive(o) == (pc[o] \in {"recorded", "approving"} /\ ~Refused(o)) \/ pc[o] = "signed" \/ wire[o] = "sent" \/ exch[o] = "accepted"

Release(o) == lock' = IF lock = o THEN "free" ELSE lock
Learn(o)   == learned' = [learned EXCEPT ![o] = TRUE]

----------------------------------------------------------------------------
(* Placing an order *)

\* [trading/orders.py:commit_prepared] a buy takes order.lock, a sell does not
Start(o) ==
  /\ pc[o] = "idle"
  /\ IF kind[o] = "buy"
     THEN lock = "free" /\ lock' = o /\ pc' = [pc EXCEPT ![o] = "locked"]
     ELSE UNCHANGED lock /\ pc' = [pc EXCEPT ![o] = "cleared"]
  /\ UNCHANGED <<kind, status, stored, linked, grace, missed, world, sync, switch, learned, blind, late>>

\* [trading/orders.py:_check_before_buy]
CheckKill(o) ==
  /\ pc[o] = "locked"
  /\ IF kill
     THEN pc' = [pc EXCEPT ![o] = "done"] /\ Release(o)
     ELSE pc' = [pc EXCEPT ![o] = "cleared"] /\ UNCHANGED lock
  /\ UNCHANGED <<kind, status, stored, linked, grace, missed, world, sync, switch, learned, blind, late>>

\* [trading/orders.py:_commit_live] one transaction: no unresolved order on the token,
\* [trading/orders.py:live_limits_problem] then the row is written
Record(o) ==
  /\ pc[o] = "cleared"
  /\ IF Change # "no_unresolved_check" /\ \E p \in Orders : status[p] \in Unresolved
     THEN /\ pc' = [pc EXCEPT ![o] = "done"]
          /\ Release(o)
          /\ UNCHANGED <<status, blind>>
     ELSE /\ pc' = [pc EXCEPT ![o] = "recorded"]
          /\ status' = [status EXCEPT ![o] = "submitting"]
          /\ blind' = (blind \/ \E p \in Orders : Alive(p) /\ ~learned[p])
          /\ UNCHANGED lock
  /\ UNCHANGED <<kind, stored, linked, grace, missed, world, sync, switch, learned, late>>

\* [polymarket/trading.py:_sign_record_send] signs, then
\* [trading/reconcile.py:expect_order] stores the id before the order leaves; the same
\* again once an allowance is approved
Sign(o) ==
  /\ pc[o] \in {"recorded", "approving"}
  /\ unseen' = (unseen \/ (kind[o] = "buy" /\ kill /\ ~Refused(o) /\ ~Killed(o)))
  /\ IF Refused(o) \/ Killed(o)
     THEN pc' = [pc EXCEPT ![o] = "done"] /\ Release(o) /\ UNCHANGED <<stored, missed>>
     ELSE /\ pc' = [pc EXCEPT ![o] = "signed"]
          /\ UNCHANGED lock
          /\ IF Change = "no_id_before_send"
             THEN UNCHANGED stored
             ELSE stored' = [stored EXCEPT ![o] = TRUE]
          /\ missed' = [missed EXCEPT ![o] = "none"]
  /\ UNCHANGED <<kind, status, linked, grace, world, sync, kill, killer, learned, blind, late>>

\* [polymarket/trading.py:_post]
Send(o) ==
  /\ pc[o] = "signed"
  /\ pc' = [pc EXCEPT ![o] = "waiting"]
  /\ wire' = [wire EXCEPT ![o] = "sent"]
  /\ late' = (late \/ (kind[o] = "buy" /\ killer = "confirmed"))
  /\ UNCHANGED <<kind, status, stored, linked, grace, missed, lock, exch, visible, asked, sync, switch, learned, blind>>

Answer(o) ==
  /\ pc[o] = "waiting"
  /\ wire[o] = "answered"
  /\ pc' = [pc EXCEPT ![o] = "done"]
  /\ Release(o)
  /\ Learn(o)
  /\ IF exch[o] = "accepted"
     THEN \* [trading/reconcile.py:confirm_order]
          /\ status' = [status EXCEPT ![o] = "live"]
          /\ linked' = [linked EXCEPT ![o] = "own"]
          /\ missed' = [missed EXCEPT ![o] = "none"]
     ELSE /\ status' = [status EXCEPT ![o] = "rejected"]
          /\ UNCHANGED <<linked, missed>>
  /\ UNCHANGED <<kind, stored, grace, world, sync, switch, blind, late>>

\* [polymarket/trading.py:_approved_after] refused for a missing allowance: the process
\* approves it, which can take minutes, and then sends the same order again
Approve(o) ==
  /\ pc[o] = "waiting"
  /\ wire[o] = "answered"
  /\ exch[o] = "refused"
  /\ ~asked[o]
  /\ asked' = [asked EXCEPT ![o] = TRUE]
  /\ pc' = [pc EXCEPT ![o] = "approving"]
  /\ wire' = [wire EXCEPT ![o] = "none"]
  /\ exch' = [exch EXCEPT ![o] = "none"]
  /\ UNCHANGED <<kind, status, stored, linked, grace, missed, lock, visible, sync, switch, learned, blind, late>>

\* [trading/orders.py:_definitely_not_placed] is false for a lost answer
NoAnswer(o) ==
  /\ pc[o] = "waiting"
  /\ pc' = [pc EXCEPT ![o] = "done"]
  /\ Release(o)
  /\ status' = [status EXCEPT ![o] = IF Change = "timeout_is_rejected" THEN "rejected" ELSE "unknown"]
  /\ UNCHANGED <<kind, stored, linked, grace, missed, world, sync, switch, learned, blind, late>>

\* The process dies. The operating system frees its lock.
\* [utils/locks.py:_file_lock]
Crash(o) ==
  /\ pc[o] \notin {"idle", "done"}
  /\ pc' = [pc EXCEPT ![o] = "done"]
  /\ Release(o)
  /\ UNCHANGED <<kind, status, stored, linked, grace, missed, world, sync, switch, learned, blind, late>>

----------------------------------------------------------------------------
(* The network, the exchange and time *)

Arrive(o) ==
  /\ wire[o] = "sent"
  /\ \/ wire' = [wire EXCEPT ![o] = "lost"] /\ UNCHANGED exch
     \/ /\ wire' = [wire EXCEPT ![o] = "answered"]
        /\ \E x \in {"accepted", "refused"} : exch' = [exch EXCEPT ![o] = x]
  /\ UNCHANGED <<order, lock, visible, asked, sync, switch, learned, blind, late>>

Show(o) ==
  /\ exch[o] = "accepted"
  /\ ~visible[o]
  /\ visible' = [visible EXCEPT ![o] = TRUE]
  /\ UNCHANGED <<order, lock, wire, exch, asked, sync, switch, learned, blind, late>>

\* Assumed unless Slow says otherwise: within the grace time, the process has sent
\* the order or died, and the request has reached the exchange or is lost.
GraceOver(o) ==
  /\ status[o] # "none"
  /\ ~grace[o]
  /\ "signing" \in Slow \/ pc[o] \notin {"recorded", "approving"}
  /\ "sending" \in Slow \/ pc[o] # "signed"
  /\ "exchange" \in Slow \/ wire[o] # "sent"
  /\ grace' = [grace EXCEPT ![o] = TRUE]
  /\ UNCHANGED <<kind, pc, status, stored, linked, missed, lock, world, sync, switch, learned, blind, late>>

\* Assumed unless Slow says otherwise: by the second reading the index shows what the
\* exchange accepted, and no sync still holds a reading from before the first.
GapOver(o) ==
  /\ missed[o] = "recent"
  /\ "exchange" \in Slow \/ exch[o] # "accepted" \/ visible[o]
  /\ "sync" \in Slow \/ \A s \in Syncs : sync[s].order # o
  /\ missed' = [missed EXCEPT ![o] = "old"]
  /\ UNCHANGED <<kind, pc, status, stored, linked, grace, lock, world, sync, switch, learned, blind, late>>

----------------------------------------------------------------------------
(* `pmbot sync` reads the exchange first and writes the ledger later *)

\* [trading/reconcile.py:reconcile_order] asks for the stored id; if the exchange does
\* not know it, [trading/reconcile.py:_resolve_unknown] looks for orders like it
Read(s, o) ==
  /\ sync[s] = Idle
  /\ status[o] \in Unresolved
  /\ LET own == visible[o]
         saw == CASE own /\ (stored[o] \/ ~Twin) -> "own"
                  [] own /\ ~stored[o] /\ Twin   -> "several"
                  [] ~own /\ Twin                -> "twin"
                  [] OTHER                       -> "nothing"
     IN sync' = [sync EXCEPT ![s] = [order |-> o, saw |-> saw]]
  /\ UNCHANGED <<order, lock, world, switch, learned, blind, late>>

\* [trading/reconcile.py:_never_took_effect] needs two readings, a while apart
Write(s) ==
  /\ sync[s] # Idle
  /\ sync' = [sync EXCEPT ![s] = Idle]
  /\ LET o == sync[s].order
         saw == sync[s].saw
     IN IF saw \in {"own", "twin"}
        THEN /\ status' = [status EXCEPT ![o] = "live"]
             /\ linked' = [linked EXCEPT ![o] = saw]
             /\ missed' = [missed EXCEPT ![o] = "none"]
             /\ learned' = [learned EXCEPT ![o] = @ \/ saw = "own"]
        ELSE IF saw = "several" \/ ~grace[o] \/ (missed[o] # "old" /\ Change # "one_reading")
        THEN /\ status' = [status EXCEPT ![o] = "unknown"]
             /\ missed' = [missed EXCEPT ![o] = IF saw = "nothing" /\ grace[o] /\ @ = "none" THEN "recent" ELSE @]
             /\ UNCHANGED <<linked, learned>>
        ELSE /\ status' = [status EXCEPT ![o] = "rejected"]
             /\ missed' = [missed EXCEPT ![o] = "none"]
             /\ learned' = [learned EXCEPT ![o] = @ \/ ~Alive(o)]
             /\ UNCHANGED linked
  /\ UNCHANGED <<kind, pc, stored, grace, lock, world, switch, blind, late>>

----------------------------------------------------------------------------
(* The kill switch *)

\* [risk/mandate.py:engage_kill_switch] writes the file, then waits for order.lock
Kill ==
  /\ killer = "off"
  /\ kill' = TRUE
  /\ killer' = "waiting"
  /\ UNCHANGED <<order, lock, world, sync, unseen, learned, blind, late>>

KillConfirmed ==
  /\ killer = "waiting"
  /\ lock = "free" \/ Change = "kill_takes_no_lock"
  /\ killer' = "confirmed"
  /\ UNCHANGED <<order, lock, world, sync, kill, unseen, learned, blind, late>>

\* [risk/mandate.py:release_kill_switch]
Resume ==
  /\ killer = "confirmed"
  /\ lock = "free"
  /\ kill' = FALSE
  /\ killer' = "off"
  /\ UNCHANGED <<order, lock, world, sync, unseen, learned, blind, late>>

----------------------------------------------------------------------------

Place(o) == \/ Start(o) \/ CheckKill(o) \/ Record(o) \/ Sign(o) \/ Send(o)
            \/ Answer(o) \/ Approve(o) \/ NoAnswer(o)

Next ==
  \/ \E o \in Orders : Place(o) \/ Crash(o) \/ Arrive(o) \/ Show(o) \/ GraceOver(o) \/ GapOver(o)
  \/ \E s \in Syncs : Write(s) \/ \E o \in Orders : Read(s, o)
  \/ Kill \/ KillConfirmed \/ Resume

\* Whatever can go on, does in the end: processes, network, time, and repeated syncs.
Fairness ==
  /\ \A o \in Orders : WF_vars(Place(o)) /\ WF_vars(Arrive(o)) /\ WF_vars(Show(o))
                       /\ WF_vars(GraceOver(o)) /\ SF_vars(GapOver(o))
  /\ \A s \in Syncs : WF_vars(Write(s)) /\ \A o \in Orders : SF_vars(Read(s, o))

Spec == Init /\ [][Next]_vars /\ Fairness

----------------------------------------------------------------------------
(* What must hold *)

TypeOK ==
  /\ kind \in [Orders -> {"buy", "sell"}]
  /\ pc \in [Orders -> {"idle", "locked", "cleared", "recorded", "signed", "waiting", "approving", "done"}]
  /\ asked \in [Orders -> BOOLEAN]
  /\ lock \in Orders \cup {"free"}
  /\ status \in [Orders -> {"none", "submitting", "unknown", "rejected", "live"}]
  /\ stored \in [Orders -> BOOLEAN]
  /\ linked \in [Orders -> {"none", "own", "twin"}]
  /\ grace \in [Orders -> BOOLEAN]
  /\ missed \in [Orders -> {"none", "recent", "old"}]
  /\ wire \in [Orders -> {"none", "sent", "lost", "answered"}]
  /\ exch \in [Orders -> {"none", "accepted", "refused"}]
  /\ visible \in [Orders -> BOOLEAN]
  /\ sync \in [Syncs -> [order : Orders \cup {"none"}, saw : {"nothing", "own", "twin", "several"}]]
  /\ kill \in BOOLEAN
  /\ killer \in {"off", "waiting", "confirmed"}

\* An order the ledger calls rejected is not on the exchange and never will be.
RejectedIsGone == \A o \in Orders : status[o] = "rejected" => ~Alive(o)

\* No new order while the outcome of an earlier one on the token is not known.
NoBlindRetry == ~blind

\* Once `kill` reports that it is confirmed, no buy leaves.
KillStopsBuys == ~late

\* A buy whose signing or approval took long still sees a `kill` that came meanwhile.
KillIsSeen == ~unseen

\* The ledger never takes someone else's order for its own.
NotMistaken == \A o \in Orders : linked[o] # "twin"

\* Every order that was recorded ends up known: live or rejected.
Settles == \A o \in Orders : (status[o] \in Unresolved) ~> (status[o] \notin Unresolved)
=============================================================================

# Messaging patterns: what tether takes from ZeroMQ

A proposal, for Carl to decide on. Sources: libzmq 4.3.5's `doc/zmq_socket.txt`
and `doc/zmq_setsockopt.txt` (the source nixpkgs builds), RFC 28/REQREP and
29/PUBSUB at rfc.zeromq.org, and the zmqlab findings (Lillecarl/pyterm#1107).

## What ZeroMQ does when a peer is slow

Each socket type fixes one action for its "mute state", the state a peer's
queue is in at its high water mark:

| socket | routing out | mute state |
| --- | --- | --- |
| PUB, XPUB, RADIO | fan out | drop, silently |
| ROUTER | to a named peer | drop, silently (block or error with `ROUTER_MANDATORY`) |
| REP | back to the asker | drop, or error, if the asker is gone |
| PUSH, DEALER, REQ, CLIENT, SCATTER | round robin | block |
| PAIR, CHANNEL | the one peer | block |
| SERVER, PEER | to a named peer | error (`EAGAIN`, `EHOSTUNREACH`) |

So ZeroMQ ties the delivery policy to the routing shape. A fan-out cannot
block (until `XPUB_NODROP`), and a round robin cannot drop.

## The lessons

Each option that ZeroMQ added later marks a default that hurt someone:

| ZeroMQ default | the fix it added later | for tether |
| --- | --- | --- |
| ROUTER drops a message to an unknown or full peer, silently | `ROUTER_MANDATORY` | a send to an unknown peer raises; a full peer blocks |
| XPUB drops at the bound, silently | `XPUB_NODROP` | nothing drops unless the channel's kind says it may, and every drop is counted |
| messages queue for a peer still connecting, and are lost if it never comes | `IMMEDIATE` | a session's outbox already holds them until a carrier comes or `linger` ends |
| REQ allows one request at a time, and a lost reply leaves it stuck | `REQ_RELAXED`, `REQ_CORRELATE`, then CLIENT/SERVER | a call carries an id; many calls run at once |
| the server learns of a new peer only from its first message | `PROBE_ROUTER` | a session server already hands out each session as it arrives |
| a subscriber that joins late misses what came before | `XPUB_WELCOME_MSG`, and the Guide's Clone pattern | a subscriber gets the current value when it joins |
| the second peer with an identity is refused | `ROUTER_HANDOVER` | a session that resumes already takes over from its old carrier |
| `CONFLATE` keeps only one single-frame message | — | a latest-wins channel is one kind of channel, per channel |

Three more come from zmqlab and from the drafts:

- **A reconnect loses and reorders messages** (zmqlab). tether's session layer
  already numbers, acks and resends.
- **High water marks count messages, not bytes.** A 10 MB message counts as
  one. tether's outbox counts bytes.
- **The draft types drop multipart messages and envelopes** (CLIENT, SERVER,
  RADIO, DISH). An envelope of identity frames is how ROUTER routes a reply,
  and it leaks into every application. tether has a labelled lane per channel,
  and a session id per peer, so it needs no envelope.

## Delivery is the channel's kind, not the pattern's

Carl, 2026-12-14: what a slow peer causes depends on the kind of message, and
important messages block. So tether splits ZeroMQ's socket type in two: the
**pattern** says who receives a message, and the **channel kind** says what a
full channel does. Any pattern carries any kind.

The kinds come from what pymux and pynixd send today, not from ZeroMQ's names:

| kind | a full channel | after a lost carrier | pymux today | pynixd today |
| --- | --- | --- | --- | --- |
| **ordered** | `send` blocks | resends from the peer's wanted number (built) | keys, paste, mouse, commands, clipboard, OSC events, file chunks, acks, the handshake | build dispatch, results, logs, path transfers |
| **keyed** | never blocks: a new value for a key replaces the unacked one | sends the newest value of each key the peer lacks (built) | `tree`, `watch`, sizes, focus, program status, modes, `forwards` (its `Told` class) | registration, telemetry samples |
| **lossy** | never blocks: the oldest unsent message drops, and the drop is counted | sends nothing again; the receiver counts what never came (built) | sound, `echo`, `behind` | — |

- **keyed generalizes `CONFLATE`.** ZeroMQ keeps one value per socket. pymux
  needs one value per key on one channel: a size per window, a focus per pane.
  pymux's `Told` replays every key on a new link because pymux has no resume.
  A tether session resumes, so the peer still has what it acked, and the
  sender resends only the newest values it lacks. `remove(key)` is a value
  too: the peer gets None, and the outbox lets it go once acked.
- **lossy drops the oldest, not the newest.** For sound, the newest packet
  is the one worth playing. ZeroMQ's PUB drops the newest.
- **Frames are ordered, built late.** A mirror frame is a delta against the
  frame before it, so a sent frame must arrive. pymux builds it only when the
  writer gets to it, so a slow peer gets the newest screen. tether gives an
  ordered channel `await channel.writable()`: it returns once every message
  sent so far is written to the lane (built). The lane's flow control, not
  the outbox, then paces the sender. This takes the place of pymux's queued
  "turns".

## The patterns

ZeroMQ needs a socket type per pattern because one socket shares one pipe per
peer. tether has a session per peer and a cheap lane per channel. So most
patterns are a few lines over `Session.open`, and some are not needed at all.

| ZeroMQ | tether | notes |
| --- | --- | --- |
| PAIR, CHANNEL | a channel | built |
| REQ/REP, DEALER/ROUTER, CLIENT/SERVER | **calls**: a request with an id, many in flight, each answered or failed (built: `tether.rpc`) | no lockstep, no envelope; replaces pymux's ~30 hand-written ask/answer pairs (Lillecarl/pyterm#1100) |
| ROUTER's identities | sessions, by id | a send to an unknown session raises |
| PUB/SUB, XPUB/XSUB, RADIO/DISH | **topics**: a subscriber joins a topic, gets its current value, then each change (built: `tether.topics`) | subscriptions travel to the publisher, as with XPUB; exact names, not byte prefixes; delivery by the topic's kind |
| PUSH/PULL, SCATTER/GATHER | **dispatch**: workers pull jobs from a queue and send each result back (built: `tether.dispatch`); or a pool calls the least-loaded worker (built: `tether.push`) | PUSH deals round robin and ignores load. A tether worker takes a job only into a free slot |
| STREAM, PEER | none | edges carry raw transports; PEER is a session |

### Calls, as built

- **One ordered channel per call.** The channel's key is the call's id. The
  caller sends a `Request` (method and payload), and the server sends one
  answer: `Returned`, or `Failed` when the handler raised or has no such
  method. A shared channel with ids would put a large answer in front of
  every other call.
- **The caller's `End` before an answer cancels the call.** The server reads
  the channel while the handler runs, and cancels the handler at that `End`.
  An answer given just as the caller left is lost. The caller wanted none,
  but the handler ran. A job that must not be lost so goes through a
  dispatch queue, not through a call.
- **Four outcomes**: `CallFailed` (the handler raised), `NoSuchMethod`,
  `CallUnanswered` (the server stopped answering calls while the handler
  ran), and `SessionLost`. After the last two the caller cannot know whether
  the handler ran.
- **Labels that start with `~` are tether's own.** `Session.accept` never
  returns their channels, and `Session.open` refuses such a label. A pattern
  takes its channels with `Session.accept_reserved(label)`, which keeps them
  from the first one on, so a call that arrives before the server is ready
  waits for it. Topics use the same.
- A side that runs no `Calls.running` leaves a call to it waiting until the
  caller cancels it or the session is lost.
- **Each call in flight holds a lane.** Over HTTP/3 a carrier has 128
  streams at once (aioquic's default). More calls wait for a stream, and so
  does every new channel. 300 quick calls at once pass, but 128 parked calls,
  such as workers waiting for jobs, would hold every stream.

### Topics, as built

- **A subscription is one channel of the topic's kind**, labelled
  `~topic/<name>`. The subscriber opens it. The name is in the label, not in
  a first message, because a keyed or lossy outbox may replace or drop a
  first message.
- **A topic belongs to no session.** One `Topic`, `KeyedTopic` or
  `LossyTopic` serves every session that runs `Topics.running` with it. A
  subscriber that leaves or loses its session costs the others nothing.
  `topic.subscribers` counts the subscribers, and `wait(count)` waits for
  them, so a publisher can do work only while someone watches.
- **What a join gets, by kind:**
  - ordered: `Joined(parts)`, from a function the publisher gives, such as
    the log so far. Carl chose the snapshot over the last message. It goes
    as a `Snapshot(parts)` header and one message per part, all put in the
    outbox at once, past its room, so it has no size limit but each part's.
    A part over the subscriber's message limit refuses the join: the
    subscriber gets `JoinRefused`. The publisher changes the state the
    snapshot reads, then calls `send`, with no await between. Each send
    takes a number before it waits, so a joiner gets each message once: in
    its snapshot, or as a message.
  - keyed: every key's value.
  - lossy: nothing from before the join.
- **A stuck ordered subscriber is cut.** A send waits for every full
  subscriber at once, and cuts one that acks nothing for `cut_after`
  seconds. One that reads slowly but steadily is kept, and the send waits
  for it. A cut subscriber reads what it has, then rejoins on its own and
  reads a new `Joined`. It so misses nothing, and the gap is marked.
- **A message over a subscriber's message limit fails the send**, and
  nothing is sent to anyone.
- **A subscription to a name the peer does not publish waits**, as does one
  of another kind.
- **Each subscription holds a lane for its whole life.** Over HTTP/3 that
  is one of 128 streams (Lillecarl/pyterm#1129).

### Dispatch, as built

- **One ordered channel per worker per queue**, labelled `~work/<name>`.
  The worker opens it and says how many jobs it runs at once. The queue
  sends a job only into a free slot, and the result comes back on the same
  channel. Free slots so hold no lanes: one worker runs 300 jobs at once over
  HTTP/3. Carl chose this over a call per free slot.
- **A `Queue` belongs to no session.** It feeds every session that runs
  `Dispatch.running` with it. `queue.run(payload)` waits for the result, and
  the first worker with a free slot takes the job.
- **A leased job stays the queue's until its result arrives.** A worker
  that leaves, or whose session is lost, while it holds a job may have run
  it. The submitter gets `JobLost` and decides. tether never requeues it.
  Carl chose this over an automatic requeue.
- **A node passes `JobLost` up.** A node's handler submits to a queue
  below. When that raises `JobLost`, the node's own submitter gets
  `JobLost` too, not `JobFailed`.
- **A worker stops without loss.** `work(..., stop=event)` asks for no more
  jobs, finishes the ones held, and returns.
- **A submitter that leaves cancels its job**: a queued job is never sent,
  and a running one is cancelled on the worker.
- **A job over the worker's message limit fails** with `JobFailed`.
- **A worker for a name the peer does not feed waits.**
- **A worker's slots may change while it runs.** `work(..., slots=Slots(n))`
  sends each change of `slots.value` as a `Want` delta. A lower value takes
  no job back: the jobs held finish, and a new one comes only once fewer than
  the value are held. Carl chose this over a stop and a rejoin.

### Push, as built

`tether.push` sends each job to the least-loaded worker, on top of keyed
topics and calls.

- **A worker publishes its load.** An `Offer` runs a handler as a method of
  the worker's `Calls`, and puts `Load(slots, taken)` under the method's
  name on the keyed topic `~load`, which the worker's `Topics` publishes.
- **A `Pool` joins each worker session** with the caller's own `Calls` and
  `Topics`. Acceptors compete for a session's channels, so the pool never
  runs its own.
- **`pool.run(payload)` calls the worker with the most free slots.** Equals
  take turns. With every worker full, or none, the job waits for a slot.
- **The pool counts its own calls in flight** beside the published load,
  which arrives a round trip late. A burst so spreads over the workers.
- **The worker holds itself to its slots.** A call over them waits at the
  worker. A late load or a second pool so never runs more.
- **A lost job is the caller's.** `SessionLost` or an unanswered call gives
  `JobLost`; a handler that raised gives `JobFailed`. tether never retries.
- **A node passes `JobLost` up**, both ways. An offer's handler that raises
  `JobLost` answers with `Lost`, not as a raise, so the pool above raises
  `JobLost`. A pull worker whose handler is `pool.run` already sends `Lost`.
- **`offer.withdraw()`** takes the worker out of every pool. Jobs it holds
  still finish. Push has no lossless stop like the queue's: a job sent just
  before the withdraw arrives still runs, but one sent to a worker that
  left `Calls.running` gets no answer.
- **A worker that ends its load subscription loses its jobs in flight.** It
  may have left `Calls.running` first, and a call to it then waits for ever,
  so the pool ends those calls with `JobLost`.
- **A job is a call**, with both gaps of calls: each job in flight holds a
  lane (Lillecarl/pyterm#1129), and an answer given just as the caller left
  is lost. A job that must not be lost goes through the queue.

## Decided, 2026-12-14

1. **A slow subscriber on an ordered topic is cut.** Each subscriber has its
   own outbox. The publisher waits for a full one only up to a bound; then
   that subscriber is cut, and it rejoins with the topic's current value. A
   stuck viewer so never stalls the others, as it does in pynixd's log
   fan-out today. ZeroMQ's guide does the same ("Suicidal Snail").
2. **Lossy is a kind**: ordered, keyed and lossy.
3. **Work dispatch, both ways.** Workers publish their capacity on a keyed
   topic and the application picks one and calls it. A round-robin helper,
   which skips full workers, sits on top for simple pools.

   Carl, later the same day: pynixd will likely move to work stealing, which
   he expects to be more efficient and to allow more complex graphs of
   builders. Then a worker pulls: it asks for work when it has room, as in
   the Guide's load-balancing broker, where a worker says READY first. Over
   tether that is a call the worker makes, answered when a job is there, so
   many calls in flight matter more than the push helper. A node in a graph
   of builders both pulls from the node above and serves the nodes below.
   Settled when dispatch was built: a worker pulls on one channel per
   queue, and a lost job goes back to the application as `JobLost`. The
   push helper is built too, on top of keyed topics and calls.
4. **A call whose session is lost fails** with `SessionLost`, and the caller
   decides. tether never runs a call twice.

# Projects, the library, hand-written programs and image uploads

What the page offers beyond "type a request", and how it is stored.

## Projects

A **project** is one program: one `.bas` file (plus `.asm`/`.inc` files if it has machine code), its own conversation with the agent (its own context: the agent remembers only that project's chat), and a little metadata. Everything a person does happens in their current project.

- **New project** at the top of the project browser starts an empty project, with a new conversation, and makes it current (an empty project already there is reused rather than adding another). The empty chat shows **four suggestions picked at random** from a pool of about thirty; they change every time.
- **Asking for a different program starts a new project.** When the current project already has a program and the request is for a different one, the agent calls its `new_project(name, summary)` tool and stops; the server then starts a new project with that name and summary and passes the same request (and any picture with it) to it, and the page follows. Changes and fixes to the current program stay in its project. In a project with no program yet the tool is refused and the agent carries on there. One program per project is enforced, not just asked for: the agent's file guard refuses to write a second `.bas` file (telling it to call `new_project`), and so does saving by hand.
- **Projects from before this rule** that hold several `.bas` programs are split when the person's library is loaded (`Library.split`): the program last run there (else the newest) keeps the project, with its conversation, history, picture and share link, and the project is renamed after it; every other program moves, with the files named like it (its `.tap`, `.asm`...), to a project of its own (id `<old id>-<program>`, named after the file, summary from the program's opening `REM` lines). Moved files are taken out of the old project's kept versions and its copy in S3. A project split off has no picture until its program is next run.
- A project has a **name** and a **summary** (one or two sentences on what the program is and does). Until the agent says otherwise both come from the first request; the agent sets them with `describe_project(name, summary)` once the program has taken shape. Each request the agent gets ends with a line naming the current project, its summary and its files. Clicking the name in the top bar renames it; hovering over it shows the summary.
- **Opening a project** from the library restores its chat history on the page, gives the agent its memory of that conversation back (the agent session is resumed), and **loads the project's program into the emulator** (the last program that was run in it), so it is on screen ready to use or change.
- **Each project at work has its own desk**: its own emulator (Fuse) and its own agent. Switching project does not stop anything: a project left while its agent is working carries on running, testing and changing its program, and its result is waiting when the person comes back. The project the page shows stays at work as long as the page is open; any other desk is closed after 30 minutes with nothing to do (`SPECDEV_DESK_IDLE_MINUTES`), or when the person chooses **Stop session** from its right-click menu, which gives back its emulator and agent process (opening the project again starts them). At most 4 desks per person (`SPECDEV_MAX_DESKS`): opening another closes the longest-idle one, and is refused if all are busy. In the project browser a dot on a project's picture shows it has a desk: green when ready, pulsing yellow while its agent works; the hover card says which. On your own machine there is only one Fuse window, so the desks take turns with it; hosted, each has its own headless Fuse.
- The conversation is kept on disk, so it also survives a restart or deploy of the service.

On disk, per person (`<data>/<person>/`; on your own machine the person is `local`):

```
account.json  log.jsonl                 budget and the log of requests, top-ups and grants (hosted)
person.json                             address, first and last seen, suspended (hosted; see the admin page)
memory.json                             the agent's notes about the person
current                                 id of the current project
projects/<id>/project.json              name, summary, created, updated, main (program to load), session, cost
projects/<id>/chat.jsonl                the conversation: one page event per line
projects/<id>/thumb.png                 the emulator screen when the last request finished
projects/<id>/programs/                 the agent's working folder: sources, tapes, uploads
projects/<id>/history.jsonl, history/<n>/   earlier versions of the source files (see History)
```

## The library (S3)

Hosted, every project is copied to `s3://<bucket>/library/<person>/<project id>/...` when a request finishes, when a file is saved by hand and when an image is uploaded. S3 is the library of record; the instance's disk is the working copy. If a person has no projects on the instance (a new or rebuilt instance) their library is fetched back from S3 the first time they appear.

The **project browser** down the left of the page lists every project in the library, one row each: its screen picture (its icon), its name, its program's file name and when it was last used. The order is most recently used first (opening a project counts as using it). Clicking a project opens it (see above), which is both "run it again" and "carry on working on it". Hovering over a project shows its name, the agent's description, its files, when it was created and last modified, its folder and what it has cost. **Find a project** filters the list by name, description, folder and file names.

- **Favourites** are listed first, under ★ Favourites.
- **Folders** are virtual: a folder is a name a project carries (`folder` in `project.json`), and the list of folder names, in order, is `projects/_folders.json` (so a folder can be empty). Each folder is a collapsible section (which ones are collapsed is remembered in the browser); projects in none come last, under Projects. The folder button beside **Find a project** makes a folder; right-clicking a folder's heading renames or deletes it (its projects move out of it, nothing is deleted).
- **Right-click a project** for: Open, Rename (in place; Enter saves, Esc cancels), Add to / Remove from favourites, Move to folder (any folder, no folder, or a new one), and Delete. Projects can also be dragged onto a folder, onto Favourites, or onto Projects (no folder).
- **Deleting** asks first. Nothing is lost for good: the project's folder moves to `<data>/<person>/deleted/` and its copy in S3 to `deleted/library/<person>/<id>/`, where an administrator can bring it back; its share link is taken down. If it was the current project, the most recently used other one opens. **«** collapses the browser to a column of pictures (remembered in the browser); on a narrow screen it is a row of pictures across the top.

## Writing programs by hand

The Program pane has **New**, **Edit**, **Save & run** and **Run**:

- **New** asks for a name (`name.bas`, `.asm` or `.inc`) and opens an empty editor. It is offered only while the project has no `.bas` program yet. The pane shows the project's program; when it has machine code files too, their names sit beside it to switch between them.
- **Edit** turns the listing into an editor; **Save & run** stores it in the project and, for a `.bas` file, runs it on the emulator. A source-format problem (missing line number, unterminated string) is shown instead of running.
- **Run** runs the shown program again.
- The agent is told, with the next request, which files were changed by hand since it last worked, so it re-reads them before changing them.
- Not available while the agent is working (one emulator per person).

## History

A version of the project's source files (`.bas`, `.asm`, `.inc`) is kept after each request to the agent and each save by hand, unless nothing changed; the last 50 are kept. The Program pane's **History** button lists them with when and why they were kept; picking one shows its files with the lines that differ from the current files marked, and **Go back to this version** puts its files back. The current files are kept as a version first, so going back can itself be undone. The agent is told, with its next request, which files changed. Not available while the agent is working.

## Share links

The Program pane's **Share** button makes a link anyone can open to play the program, without signing in: a page that runs the program's tape (as it was last run) in [JSSpeccy 3](https://github.com/gasman/jsspeccy3), a Spectrum emulator in the browser, with links to download the tape and the source. The link stays the same when it is updated after a change; **Stop sharing** takes it down. Hosted, the page, tape and source are copied to `s3://<bucket>/site/play/<id>.*` and the emulator to `site/player/` (by `deploy.py`), so a shared program plays even while the workbench is asleep. The id is random (16 characters) so links cannot be guessed; anyone who has one can pass it on.

## Uploading an image

The chat box has an **Image** button. The picture is shrunk in the browser (longest side 1568 pixels, JPEG), stored in the project as `upload-N.jpg`, shown in the chat, and the agent is told to look at it. A choice beside it says what it is:

- **Program listing** - a photo or scan of printed or hand-written program text. The agent transcribes it to a `.bas` file, keeping the line numbers, runs it, fixes what the emulator rejects, and reports anything it could not read.
- **Picture to draw** - any image. The agent writes a BASIC program that draws a line-art version with `PLOT`/`DRAW`/`CIRCLE` on the 256x176 screen, runs it, compares a screenshot with the original and refines it.
- Whatever is typed in the chat box is sent with the image as extra instructions.

Limits: PNG, JPEG, GIF or WebP; 6 MB after shrinking.

## API (all under the person's sign-in)

```
GET  /api/projects                 {current, folders, desks: {id: "working"|"active"}, projects: [{id, name, summary, created, updated, used, favourite, folder, files, cost, thumb}]}
GET  /api/thumb?id=ID              a project's thumbnail
POST /api/project/new              start a project and make it current
POST /api/project/open {id}        make a project current; restores chat, loads its program
POST /api/project/rename {name, id?}      rename a project (the current one without id)
POST /api/project/favourite {id, on}      add to or remove from favourites
POST /api/project/move {id, folder}       put a project in a folder ("" = none)
POST /api/project/delete {id}             delete a project (kept in deleted/)
POST /api/project/stop {id}               close a project's desk (not the one open)
POST /api/folder/new {name}, /api/folder/rename {name, to}, /api/folder/delete {name}
GET  /api/run-frame?project=P&id=I the screen at the end of one of the agent's runs (the page's strip of runs)
POST /api/file {name, text}        save a source file in the current project
POST /api/run {name}               run a program from the current project now
POST /api/message {text, image?, kind?}    image = {type, data (base64)}; kind = "listing" | "picture"
GET  /api/events.stream            the page's updates; each carries {project: {id, name, summary, share, admin}}
GET  /api/history                  {versions: [{n, at, why, files}]}, newest first
GET  /api/history/file?n=N&name=F  a file as it was in version N
POST /api/history/restore {n}      put version N back; {changed: [names]}
POST /api/share                    make or update the project's share link; {link: "/play/<id>.html"}
POST /api/share/stop               take it down
GET  /play/<id>.html, /player/...  the shared page and the emulator (served by the bucket when hosted)
```

## Not included

Working on a project together with another person, and more than one program "slot" per project (a project can hold several files; the one last run is the one loaded).

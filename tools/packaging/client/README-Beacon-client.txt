Beacon Client - trial build (IntelAvatar_Client)
=================================================

What it is
  IntelAvatar with the Beacon (Handsfree) review page, for a case owner's
  own PC. It lists the AI-drafted IPS replies for YOUR cases, lets you edit
  them, and posts the one you approve to IPS under your own account.
  The analysis rounds themselves run on the Beacon server; this client
  never schedules them.

Before you start
  - Windows 11 on the Intel network (or VPN): the app reads the shared
    Beacon queue and keys from \\infs089b.iil.intel.com\HOME\WirelessCE.
  - Google Chrome installed. The app signs you in to IPS (Salesforce) with
    Intel SSO through Chrome; the matching ChromeDriver is downloaded on
    first start.
  - Unzip the whole folder somewhere local (e.g. C:\Tools\IntelAvatar_Client).
    Do not run the exe from inside the zip.

Start
  Double-click "Beacon Client.bat"
  (same as running IntelAvatar_Client_v*.exe --handsfree).
  The first start takes about a minute: it fetches keys, Chrome driver and
  skills, then opens the Beacon page in its own Chrome window. A console
  window stays open in the background; close it to stop the app.

On the page
  - Top right of "Review queue": a green badge "IPS: <your name>" means the
    sign-in worked. If it says "not signed in", click "Sign in to IPS" and
    complete Intel SSO in the Chrome window that opens.
  - The queue shows only the cases IPS lists under your name. Tick
    "everyone's cases" to see all owners.
  - "Analyze this case": type a case number and the request goes to the
    Beacon server, which runs the analysis. "My requests" under the
    button follows each case you sent: waiting (and why: the server is in
    a round, cases ahead of yours, the server is down), analyzing, then
    ready with "Open draft", or failed with the reason and "Try again".
    It is still there after you reload or reopen the page; a result stays
    listed for a day or until you press Dismiss.
    When a case finishes while the page is open you are told: a message
    on the page, a mark in the window title and, once you allowed it in
    the browser (asked the first time you send a case), a Windows
    notification you can click to open the draft. With the page closed
    there is no notification; the result is in "My requests" when you
    open it again.
  - Open a draft and edit the text if needed. Under the text, "Post as"
    decides who sees the comment: "Internal to Intel" is preselected on
    every draft; pick "External to customer" only when the reply is meant
    for the customer. Then Approve. The confirm names the account the
    comment will be posted as; afterwards the panel shows
    "posted to IPS as <name>" read back from IPS, with the visibility.
  - "Open in Avatar analysis" opens the Avatar chatbot with the case's
    decoded log preloaded and the issue filled in. It is greyed out with
    "no log to analysis" when the server analysed the case without a log.
    The log is copied from the share to this PC first (started as soon as
    you open the draft), because the chatbot is slow on a log it has to
    read over the network; the copies are under
    IntelAvatar_files\handsfree\handoff_logs and removed after two weeks
    without use.
  - A request that ends as "failed: the AI reader did not answer" means
    the AI service did not respond while the server read the case. Nothing
    was drafted for the customer; press "Try again" a few minutes later.
  - "My settings" holds the two settings of THIS PC: dry run (Approve
    posts nothing while it is on) and Post backend. They apply only to
    the drafts you approve here. Everything else, and the automatic
    analysis itself, is set and started on the Beacon server.
  - From the Avatar home page, "Open Handsfree" on the Handsfree
    dashboard opens this page.

Where things are
  Logs and local data: %USERPROFILE%\Downloads\IntelAvatar_files\logs
  Shared queue:        \\infs089b.iil.intel.com\HOME\WirelessCE\Intel_WirelessCE_Avatar\handsfree

Feedback
  Charles P Chu (charles.p.chu@intel.com)

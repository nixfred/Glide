import QtQuick
import QtQuick.Layouts
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import qs.Ui

Panel {
  id: root
  moduleName: "nixfred.glide"
  ipcTarget: "nixfred.glide"
  property var daemonState: ({running: false, ready: false, connected: false, peer: "", peers: [], handoff_log: [], error: ""})
  property var inventory: ({self: {}, devices: [], layout: {machines: []}, lan: [], monitors: [], unverified_changes: [], discovery_running: true})
  property var draft: []
  property var snapshots: []
  property string activeTab: "nearby"
  property string selected: ""
  property bool dirty: false
  property bool dragging: false
  property string message: ""
  property bool failed: false
  property real animationPhase: 0
  property string lastInventoryJson: ""
  property int scanGen: 0
  property bool scanPending: false
  property bool applyStreamDone: false
  property bool applyExited: false
  property string applyRawOut: ""
  readonly property string helper: decodeURIComponent(Qt.resolvedUrl("scripts/glide-control.py").toString().replace(/^file:\/\//, ""))
  readonly property string networkHelper: decodeURIComponent(Qt.resolvedUrl("scripts/network.py").toString().replace(/^file:\/\//, ""))
  readonly property bool busy: apply.running || control.running || confirmIpsProcess.running || restoreSnapProcess.running
  readonly property string statusText: daemonState.error ? "Needs attention" : !daemonState.running ? "Paused" : daemonState.connected ? "Connected" : daemonState.ready ? "Ready to glide" : "Ready"
  readonly property var unverifiedChanges: inventory.unverified_changes || []
  readonly property string peerSummaryText: {
    var ps = daemonState.peers || []
    if (ps.length > 0) {
      return ps.map(function(p) { return (p.alive ? "● " : "○ ") + (p.name || p.position) }).join("   ")
    }
    return daemonState.peer ? ("PAIRED  /  " + daemonState.peer.toUpperCase()) : "LAN ONLY  /  ENCRYPTED"
  }
  readonly property string bannerText: message !== "" ? message : (daemonState.error || (unverifiedChanges.length > 0 ? ("Unverified LAN address change for " + unverifiedChanges.map(function(c) { return c.name + " (" + c.new_ip + ")" }).join(", ") + ". Confirm via SSH before applying.") : ""))
  readonly property bool bannerFailed: message !== "" ? failed : !!daemonState.error
  readonly property var selectedMachine: draft.find(function(n) { return n.id === root.selected }) || inventory.devices.find(function(n) { return n.id === root.selected }) || null
  readonly property bool selectedInLayout: draft.some(function(n) { return n.id === root.selected })
  readonly property bool selectedInSavedLayout: inventory.layout.machines.some(function(n) { return n.id === root.selected })
  readonly property bool selectedIsManualPeer: inventory.devices.some(function(n) { return n.id === root.selected && n.manual === true })
  readonly property bool selectedCanAuthorize: !!root.selectedMachine && root.selected !== root.inventory.self.id && (inventory.devices.some(function(d) { return d.id === root.selected && d.reachable !== false }) || selectedInLayout)
  implicitWidth: button.implicitWidth
  implicitHeight: button.implicitHeight

  function refresh() { if (!poll.running) poll.running = true }
  function loadSnapshots() { if (!snapshotsProcess.running) snapshotsProcess.running = true }
  function confirmAddresses() {
    if (busy) return
    message = "Verifying address changes over SSH…"; failed = false
    confirmIpsProcess.running = true
  }
  function restoreSnapshot(name) {
    if (busy) return
    message = "Restoring snapshot…"; failed = false
    restoreSnapProcess.command = ["python3", networkHelper, "restore-snapshot", name]
    restoreSnapProcess.running = true
  }
  function cycleExitMonitor() {
    var mons = inventory.monitors || []
    if (mons.length < 2) return
    var next = JSON.parse(JSON.stringify(draft))
    var idx = next.findIndex(function(n) { return n.id === root.inventory.self.id })
    if (idx < 0) return
    var cur = next[idx].exit_monitor || ""
    var pos = mons.indexOf(cur)
    var nxt = (pos < 0) ? mons[0] : (pos + 1 < mons.length ? mons[pos + 1] : "")
    if (nxt) next[idx].exit_monitor = nxt
    else delete next[idx].exit_monitor
    draft = next
    dirty = true
    content.forceActiveFocus()
  }
  function scan() {
    if (dragging || apply.running) return
    if (scanProcess.running) { scanPending = true; return }
    scanProcess.activeGen = root.scanGen
    scanProcess.running = true
  }
  function reloadDraft() {
    if (busy) return
    draft = JSON.parse(JSON.stringify(inventory.layout.machines))
    dirty = false
    message = ""
    failed = false
    content.forceActiveFocus()
  }
  function act(action) {
    if (busy) return
    var pausing = action === "pause" || (action === "toggle" && daemonState.running)
    message = pausing ? "Pausing sharing…" : "Resuming sharing…"
    failed = false
    control.command = ["python3", helper, action]
    control.running = true
    content.forceActiveFocus()
  }
  function moveMachine(index, x, y) {
    if (busy || index < 0 || index >= draft.length) return false
    x = Math.max(-2, Math.min(2, x)); y = Math.max(-1, Math.min(1, y))
    if (draft[index].x === x && draft[index].y === y) return false
    if (draft.some(function(n, i) { return i !== index && n.x === x && n.y === y })) {
      message = "Choose an empty position."; failed = true; return false
    }
    var updated = JSON.parse(JSON.stringify(draft))
    updated[index].x = x; updated[index].y = y
    draft = updated; dirty = true; message = "Layout changed. Apply to update every machine."; failed = false
    return true
  }
  function nudge(dx, dy) {
    var i = draft.findIndex(function(n) { return n.id === root.selected })
    if (i >= 0) moveMachine(i, draft[i].x + dx, draft[i].y + dy)
  }
  function addSelected() {
    if (!selectedMachine || selectedInLayout || draft.length >= 9 || busy) return
    var n = Object.assign({}, selectedMachine)
    var spots = [[-1,0],[1,0],[0,-1],[0,1],[-2,0],[2,0],[-1,-1],[1,-1],[-1,1],[1,1],[-2,-1],[2,-1],[-2,1],[2,1]]
    for (var i = 0; i < spots.length; i++) {
      var x = spots[i][0], y = spots[i][1]
      if (!draft.some(function(p) { return p.x === x && p.y === y })) {
        n.x = x; n.y = y; draft = draft.concat([n]); dirty = true
        message = "Drag the machine into place, then Apply."; failed = false
        content.forceActiveFocus()
        return
      }
    }
  }
  function removeSelected() {
    if (selected === inventory.self.id || busy) return
    draft = draft.filter(function(n) { return n.id !== root.selected })
    dirty = true; message = "Apply to remove this machine and revoke its old neighbors."; failed = false
    content.forceActiveFocus()
  }
  function authorize() {
    if (busy || !selectedCanAuthorize) return
    var targetId = selected
    root.close()
    Quickshell.execDetached(["xdg-terminal-exec", "--", "python3", networkHelper, "authorize", targetId])
  }
  // Both run in a terminal: SSH host-key and sudo prompts need one.
  function addByAddress() {
    if (busy) return
    root.close()
    Quickshell.execDetached(["xdg-terminal-exec", "--", "python3", networkHelper, "add-peer"])
  }
  function forgetSelected() {
    if (!selectedIsManualPeer || selectedInLayout || selectedInSavedLayout || busy) return
    var targetId = selected
    root.close()
    Quickshell.execDetached(["xdg-terminal-exec", "--", "python3", networkHelper, "remove-peer", targetId])
  }
  function finishApply() {
    if (!applyStreamDone || !applyExited) return
    try {
      var response = JSON.parse(applyRawOut)
      if (response.ok) {
        root.dirty = false
        root.failed = false
        if (response.result && response.result.warnings && response.result.warnings.length > 0) {
          root.message = "Layout applied. Note: " + response.result.warnings.join("; ")
        } else {
          root.message = "Layout applied to every machine."
        }
      } else {
        root.message = response.error || "Layout update failed."
        root.failed = true
      }
    } catch(e) {
      root.message = "Layout update result could not be read. Scan again to check the current layout."
      root.failed = true
    }
    root.scan()
    root.refresh()
  }
  function saveLayout() {
    if (busy || !dirty) return
    scanGen += 1
    scanPending = false
    applyStreamDone = false
    applyExited = false
    applyRawOut = ""
    message = "Checking SSH identities and updating the layout…"; failed = false
    apply.payload = JSON.stringify({version: 1, machines: draft})
    apply.stdinEnabled = true
    apply.running = true
    content.forceActiveFocus()
  }
  onOpenedChanged: if (opened) { refresh(); scan() }

  ShellIpc {
    target: "glide-layout"
    function inspect(): string {
      return JSON.stringify({draft: root.draft, saved: root.inventory.layout, selected: root.selected,
        dirty: root.dirty, busy: root.busy, message: root.message, failed: root.failed,
        panelWidth: popup.contentWidth, panelHeight: popup.contentHeight,
        contentHeight: content.implicitHeight, availableHeight: popup.availableCardHeight})
    }
    function selectMachine(id: string): void { root.selected = id }
    function moveSelected(dx: int, dy: int): void { root.nudge(dx, dy) }
    function applyLayout(): void { root.saveLayout() }
    function resetDraft(): void { root.reloadDraft() }
  }
  Process {
    id: snapshotsProcess
    command: ["python3", root.networkHelper, "snapshots"]
    stdout: StdioCollector { onStreamFinished: { try { var r = JSON.parse(text); if (r.ok) root.snapshots = r.result || [] } catch(e) {} } }
  }
  Process {
    id: confirmIpsProcess
    command: ["python3", root.networkHelper, "confirm-addresses"]
    stdout: StdioCollector { onStreamFinished: {
      try {
        var r = JSON.parse(text)
        if (!r.ok) { root.message = r.error || "Address confirmation failed."; root.failed = true }
        else {
          var c = (r.result.confirmed || []).length
          var f = (r.result.failed || []).length
          if (f > 0) {
            root.message = "Confirmed " + c + "; failed: " + r.result.failed.map(function(x) { return x.name }).join(", ")
            root.failed = true
          } else {
            root.message = c > 0 ? ("Verified " + c + " address change(s) over SSH. Apply layout to sync.") : "No address changes to confirm."
            root.failed = false
          }
        }
      } catch(e) { root.message = "Could not read confirmation result."; root.failed = true }
      root.scan()
    } }
  }
  Process {
    id: restoreSnapProcess
    stdout: StdioCollector { onStreamFinished: {
      try {
        var r = JSON.parse(text)
        if (!r.ok) { root.message = r.error || "Snapshot restore failed."; root.failed = true }
        else { root.dirty = false; root.message = "Snapshot restored locally."; root.failed = false }
      } catch(e) { root.message = "Could not read restore result."; root.failed = true }
      root.scan(); root.refresh(); root.loadSnapshots()
    } }
  }
  Process {
    id: poll
    command: ["python3", root.helper, "status"]
    stdout: StdioCollector { onStreamFinished: { try { root.daemonState = JSON.parse(text) } catch(e) {} } }
  }
  Process {
    id: control
    stderr: StdioCollector { id: controlErr }
    onExited: function(code) {
      root.refresh()
      var err = controlErr.text.trim()
      if (code !== 0) {
        root.message = err ? err.split("\n").pop() : "Sharing action failed."
        root.failed = true
      } else if (err) {
        root.message = err.split("\n").pop()
        root.failed = false
      } else {
        root.message = ""
        root.failed = false
      }
    }
  }
  Process {
    id: scanProcess
    property int activeGen: 0
    command: ["python3", root.networkHelper, "inventory"]
    stdout: StdioCollector { onStreamFinished: {
      if (scanProcess.activeGen !== root.scanGen) return
      try {
        var response = JSON.parse(text)
        if (!response.ok) { root.message = response.error; root.failed = true; return }
        var serialized = JSON.stringify(response.result)
        if (serialized !== root.lastInventoryJson) {
          root.lastInventoryJson = serialized
          root.inventory = response.result
        }
        if (!root.dirty && !root.dragging) {
          var nextDraft = JSON.stringify(response.result.layout.machines)
          if (JSON.stringify(root.draft) !== nextDraft) {
            root.draft = JSON.parse(nextDraft)
          }
        }
        if (response.result.layout_stale && !root.dirty) {
          root.dirty = true
          root.message = "LAN address changed. Apply layout to update every machine."
          root.failed = false
        }
        var exists = root.draft.some(function(n) { return n.id === root.selected })
          || root.inventory.devices.some(function(n) { return n.id === root.selected })
        if (!exists) root.selected = response.result.self.id || ""
        if (root.opened && !content.activeFocus) content.forceActiveFocus()
      } catch(e) { root.message = "Could not read LAN discovery."; root.failed = true }
    } }
    onExited: {
      if (root.scanPending) {
        root.scanPending = false
        root.scan()
      }
    }
  }
  Process {
    id: apply
    property string payload: ""
    command: ["python3", root.networkHelper, "deploy"]
    onStarted: { write(payload + "\n"); stdinEnabled = false }
    stdout: StdioCollector { onStreamFinished: {
      root.applyRawOut = text
      root.applyStreamDone = true
      root.finishApply()
    } }
    onExited: function(code) {
      root.applyExited = true
      if (!root.applyStreamDone && code !== 0) {
        root.applyStreamDone = true
      }
      root.finishApply()
    }
  }
  Timer { interval: 40; repeat: true; running: root.opened && root.daemonState.running; onTriggered: { root.animationPhase = (root.animationPhase + 0.012) % 1; circuitry.requestPaint() } }
  Timer { interval: 2000; repeat: true; running: true; triggeredOnStart: true; onTriggered: root.refresh() }
  Timer { interval: 5000; repeat: true; running: root.opened && !root.dragging; onTriggered: root.scan() }
  BarIconButton {
    id: button
    anchors.fill: parent
    bar: root.bar
    text: ""
    iconComponent: Component {
      Image {
        source: Qt.resolvedUrl("assets/glide-icon.png")
        anchors.fill: parent
        fillMode: Image.PreserveAspectFit
        smooth: true
      }
    }
    dimmed: !root.daemonState.running
    tooltipText: "Glide · " + root.statusText
      + (root.daemonState.peer ? " (" + root.daemonState.peer + ")" : "")
      + (root.daemonState.error ? "\n" + root.daemonState.error : "")
      + "\nLAN mouse and keyboard sharing\nRight-click to pause or resume"
    onPressed: function(b) { if (b === Qt.RightButton) root.act("toggle"); else root.toggle() }
  }

  component Label: Text {
    textFormat: Text.PlainText
    color: Commons.Color.foreground
    font.family: Style.font.family
    font.pixelSize: Style.font.body
    wrapMode: Text.WordWrap
  }
  component Action: Button {
    focusable: true
    bordered: true
    onEnabledChanged: if (!enabled && activeFocus) content.forceActiveFocus()
  }

  KeyboardPanel {
    id: popup
    anchorItem: button
    owner: root
    bar: root.bar
    open: root.opened
    focusTarget: content
    contentWidth: fittedContentWidth(Style.space(940))
    contentHeight: fittedContentHeight(content.implicitHeight)
    ColumnLayout {
      id: content
      width: parent.width
      spacing: Style.space(12)
      focus: true
      Keys.onEscapePressed: root.close()
      Keys.onLeftPressed: root.nudge(-1, 0)
      Keys.onRightPressed: root.nudge(1, 0)
      Keys.onUpPressed: root.nudge(0, -1)
      Keys.onDownPressed: root.nudge(0, 1)
      Rectangle {
        Layout.fillWidth: true
        implicitHeight: Style.space(80)
        radius: Style.space(10)
        color: Qt.alpha(Commons.Color.accent, 0.075)
        border.color: Qt.alpha(Commons.Color.accent, 0.22)
        RowLayout {
          anchors.fill: parent
          anchors.margins: Style.space(14)
          spacing: Style.space(16)
          Item {
            Layout.preferredWidth: Style.space(92)
            Layout.fillHeight: true
            Repeater {
              model: 3
              Rectangle {
                required property int index
                x: Style.space(index * 24 + 2)
                y: Style.space(index === 1 ? 0 : 12)
                width: Style.space(35); height: Style.space(26)
                radius: Style.space(4)
                color: Commons.Color.background
                border.color: Commons.Color.accent
                border.width: index === 1 ? 2 : 1
                Rectangle { anchors.fill: parent; anchors.margins: 4; radius: 2; color: Qt.alpha(Commons.Color.accent, 0.15 + parent.index * 0.06) }
                Rectangle { anchors.top: parent.bottom; anchors.horizontalCenter: parent.horizontalCenter; width: Style.space(2); height: Style.space(5); color: Commons.Color.accent }
                Rectangle { anchors.top: parent.bottom; anchors.topMargin: Style.space(5); anchors.horizontalCenter: parent.horizontalCenter; width: Style.space(16); height: Style.space(2); color: Commons.Color.accent }
              }
            }
          }
          Column {
            spacing: Style.space(3)
            Label { text: "GLIDE"; font.pixelSize: Style.space(27); font.bold: true; font.letterSpacing: Style.space(5) }
            Label { text: "ONE DESK. EVERY MACHINE."; color: Commons.Color.accent; font.pixelSize: Style.font.caption; font.letterSpacing: Style.space(1) }
          }
          Item { Layout.fillWidth: true }
          Column {
            spacing: Style.space(5)
            Label {
              text: root.statusText.toUpperCase()
              color: root.daemonState.error ? Commons.Color.urgent : root.daemonState.ready ? Commons.Color.accent : Commons.Color.foreground
              font.bold: true
              horizontalAlignment: Text.AlignRight
              anchors.right: parent.right
            }
            Label {
              text: root.peerSummaryText
              color: Qt.alpha(Commons.Color.foreground, 0.55)
              font.pixelSize: Style.font.caption
              maximumLineCount: 1
              elide: Text.ElideRight
            }
          }
          Action { text: root.daemonState.running ? "Pause" : "Resume"; enabled: !root.busy; onClicked: root.act("toggle") }
        }
      }
      Label { Layout.fillWidth: true; text: "Drag machines to match your desk. Cross an edge to share; move the receiving machine's own mouse/keyboard or press Ctrl+Shift+Esc to return home." }
      Item {
        id: board
        Layout.fillWidth: true
        implicitHeight: Style.space(246)
        readonly property real cellWidth: width / 5
        readonly property real cellHeight: height / 3
        Rectangle {
          anchors.fill: parent
          radius: Style.space(9)
          color: Qt.alpha(Commons.Color.background, 0.65)
          border.color: Qt.alpha(Commons.Color.accent, 0.2)
        }
        Canvas {
          id: circuitry
          anchors.fill: parent
          onWidthChanged: requestPaint()
          onHeightChanged: requestPaint()
          Connections {
            target: root
            function onDraftChanged() { circuitry.requestPaint() }
            function onDaemonStateChanged() { circuitry.requestPaint() }
            function onDirtyChanged() { circuitry.requestPaint() }
          }
          onPaint: {
            var ctx = getContext("2d")
            ctx.reset()
            var accent = Commons.Color.accent
            ctx.fillStyle = Qt.alpha(accent, 0.18)
            for (var gx = 12; gx < width; gx += 24) for (var gy = 12; gy < height; gy += 24) ctx.fillRect(gx, gy, 1, 1)
            for (var a = 0; a < root.draft.length; a++) {
              var n = root.draft[a]
              for (var b = a + 1; b < root.draft.length; b++) {
                var m = root.draft[b]
                if (n.x !== m.x && n.y !== m.y) continue
                var between = root.draft.some(function(k) {
                  return n.y === m.y ? (k.y === n.y && k.x > Math.min(n.x, m.x) && k.x < Math.max(n.x, m.x)) : (k.x === n.x && k.y > Math.min(n.y, m.y) && k.y < Math.max(n.y, m.y))
                })
                if (between) continue
                var x1 = (n.x + 2.5) * board.cellWidth, y1 = (n.y + 1.5) * board.cellHeight
                var x2 = (m.x + 2.5) * board.cellWidth, y2 = (m.y + 1.5) * board.cellHeight
                var bend = n.y === m.y ? (n.y === -1 ? board.cellHeight * 0.45 : -board.cellHeight * 0.45) : board.cellWidth * 0.42
                var c1x = n.y === m.y ? x1 : x1 + bend, c1y = n.y === m.y ? y1 + bend : y1
                var c2x = n.y === m.y ? x2 : x2 + bend, c2y = n.y === m.y ? y2 + bend : y2
                ctx.beginPath(); ctx.moveTo(x1, y1); ctx.bezierCurveTo(c1x, c1y, c2x, c2y, x2, y2)
                ctx.lineWidth = 5; ctx.strokeStyle = Qt.alpha(accent, 0.10); ctx.stroke()
                ctx.lineWidth = 1.5; ctx.strokeStyle = Qt.alpha(accent, root.dirty ? 0.35 : 0.7); ctx.stroke()
                if (root.daemonState.running) {
                  var t = (root.animationPhase + a * 0.17) % 1, u = 1 - t
                  var px = u * u * u * x1 + 3 * u * u * t * c1x + 3 * u * t * t * c2x + t * t * t * x2
                  var py = u * u * u * y1 + 3 * u * u * t * c1y + 3 * u * t * t * c2y + t * t * t * y2
                  ctx.beginPath(); ctx.arc(px, py, 5, 0, Math.PI * 2); ctx.fillStyle = Qt.alpha(accent, 0.15); ctx.fill()
                  ctx.beginPath(); ctx.arc(px, py, 2, 0, Math.PI * 2); ctx.fillStyle = accent; ctx.fill()
                }
              }
            }
          }
        }
        Repeater {
          model: 15
          Rectangle {
            required property int index
            x: (index % 5) * board.cellWidth + 3
            y: Math.floor(index / 5) * board.cellHeight + 3
            width: board.cellWidth - 6; height: board.cellHeight - 6
            radius: Style.space(6)
            color: "transparent"
            border.color: Qt.alpha(Commons.Color.foreground, 0.06)
            Label { anchors.centerIn: parent; text: "·"; color: Qt.alpha(Commons.Color.accent, 0.2) }
          }
        }
        Repeater {
          model: root.draft
          Rectangle {
            id: machineCard
            required property var modelData
            required property int index
            objectName: "glide-machine-" + modelData.name
            x: (modelData.x + 2) * board.cellWidth + 14
            y: (modelData.y + 1) * board.cellHeight + 6
            width: board.cellWidth - 28; height: board.cellHeight - 18
            z: dragArea.drag.active ? 10 : 1
            radius: Style.space(6)
            function snapToGrid() {
              x = Qt.binding(function() { return (modelData.x + 2) * board.cellWidth + 14 })
              y = Qt.binding(function() { return (modelData.y + 1) * board.cellHeight + 6 })
            }
            gradient: Gradient {
              GradientStop { position: 0; color: Qt.tint(Commons.Color.background, Qt.alpha(Commons.Color.accent, root.selected === machineCard.modelData.id ? 0.25 : 0.12)) }
              GradientStop { position: 1; color: Commons.Color.background }
            }
            border.color: root.selected === modelData.id ? Commons.Color.accent : Qt.alpha(Commons.Color.accent, 0.45)
            border.width: root.selected === modelData.id ? 2 : 1
            Rectangle {
              anchors.fill: parent; anchors.margins: -4; z: -1
              radius: Style.space(8); color: "transparent"
              border.width: 3; border.color: Qt.alpha(Commons.Color.accent, root.selected === machineCard.modelData.id ? 0.16 : 0.04)
            }
            Rectangle { anchors.top: parent.bottom; anchors.horizontalCenter: parent.horizontalCenter; width: Style.space(3); height: Style.space(5); color: Qt.alpha(Commons.Color.accent, 0.7) }
            Rectangle { anchors.top: parent.bottom; anchors.topMargin: Style.space(5); anchors.horizontalCenter: parent.horizontalCenter; width: Style.space(30); height: Style.space(2); radius: 1; color: Qt.alpha(Commons.Color.accent, 0.65) }
            Rectangle { x: Style.space(7); y: Style.space(7); width: Style.space(4); height: width; radius: width / 2; color: root.daemonState.running ? Commons.Color.accent : Qt.alpha(Commons.Color.foreground, 0.35) }
            Column {
              anchors.centerIn: parent
              width: parent.width - Style.space(10)
              spacing: Style.space(3)
              Label { width: parent.width; horizontalAlignment: Text.AlignHCenter; text: machineCard.modelData.name; font.bold: true; maximumLineCount: 1; elide: Text.ElideRight }
              Label { width: parent.width; horizontalAlignment: Text.AlignHCenter; text: machineCard.modelData.id === root.inventory.self.id ? "This machine" : machineCard.modelData.ip; font.pixelSize: Style.font.caption; color: Qt.alpha(Commons.Color.foreground, 0.7); maximumLineCount: 1; elide: Text.ElideRight }
            }
            MouseArea {
              id: dragArea
              anchors.fill: parent
              enabled: !root.busy
              cursorShape: pressed ? Qt.ClosedHandCursor : Qt.OpenHandCursor
              drag.target: machineCard
              drag.minimumX: 0; drag.maximumX: board.width - machineCard.width
              drag.minimumY: 0; drag.maximumY: board.height - machineCard.height
              onPressed: { root.selected = machineCard.modelData.id; root.dragging = true; content.forceActiveFocus() }
              onCanceled: { root.dragging = false; machineCard.snapToGrid() }
              onReleased: {
                root.dragging = false
                if (!root.moveMachine(machineCard.index, Math.round((machineCard.x - 14) / board.cellWidth) - 2, Math.round((machineCard.y - 6) / board.cellHeight) - 1)) {
                  machineCard.snapToGrid()
                }
              }
            }
          }
        }
      }
      RowLayout {
        Layout.fillWidth: true
        Label { text: root.selectedMachine ? root.selectedMachine.name : "Select a machine"; font.bold: true; Layout.minimumWidth: Style.space(75); Layout.maximumWidth: Style.space(180); maximumLineCount: 1; elide: Text.ElideRight }
        Action { text: "←"; enabled: root.selectedInLayout && !root.busy; onClicked: root.nudge(-1, 0) }
        Action { text: "↑"; enabled: root.selectedInLayout && !root.busy; onClicked: root.nudge(0, -1) }
        Action { text: "↓"; enabled: root.selectedInLayout && !root.busy; onClicked: root.nudge(0, 1) }
        Action { text: "→"; enabled: root.selectedInLayout && !root.busy; onClicked: root.nudge(1, 0) }
        Item { Layout.fillWidth: true }
        Action {
          visible: root.selected === root.inventory.self.id && (root.inventory.monitors || []).length > 1
          text: "Exit: " + ((root.selectedMachine && root.selectedMachine.exit_monitor) ? root.selectedMachine.exit_monitor : "Auto")
          enabled: !root.busy
          onClicked: root.cycleExitMonitor()
        }
        Action { text: "Install & authorize"; enabled: root.selectedCanAuthorize && !root.busy; onClicked: root.authorize() }
        Action { text: "Remove"; enabled: root.selectedInLayout && root.selected !== root.inventory.self.id && !root.busy; onClicked: root.removeSelected() }
        Action { visible: root.selectedIsManualPeer; text: "Forget"; enabled: !root.selectedInLayout && !root.selectedInSavedLayout && !root.busy; onClicked: root.forgetSelected() }
      }
      RowLayout {
        Layout.fillWidth: true
        Action { text: "Nearby"; selected: root.activeTab === "nearby"; onClicked: root.activeTab = "nearby" }
        Action { text: "Log (" + (root.daemonState.handoff_log || []).length + ")"; selected: root.activeTab === "log"; onClicked: { root.activeTab = "log"; root.refresh() } }
        Action { text: "Snapshots"; selected: root.activeTab === "snapshots"; onClicked: { root.activeTab = "snapshots"; root.loadSnapshots() } }
        Item { Layout.fillWidth: true }
        Action { visible: root.unverifiedChanges.length > 0; text: "Confirm IPs"; enabled: !root.busy; onClicked: root.confirmAddresses() }
        Action { text: "Add by address"; enabled: !root.busy; onClicked: root.addByAddress() }
        Action { text: scanProcess.running ? "Scanning…" : "Scan LAN"; enabled: !scanProcess.running && !root.busy; onClicked: root.scan() }
      }
      Flickable {
        Layout.fillWidth: true
        Layout.preferredHeight: Math.min(Math.max(nearby.implicitHeight, logList.implicitHeight, snapList.implicitHeight), Style.space(104))
        clip: true
        contentWidth: width
        contentHeight: root.activeTab === "nearby" ? nearby.implicitHeight : root.activeTab === "log" ? logList.implicitHeight : snapList.implicitHeight
        interactive: contentHeight > height
        boundsBehavior: Flickable.StopAtBounds
        Flow {
          id: nearby
          visible: root.activeTab === "nearby"
          width: parent.width
          spacing: Style.space(6)
          Repeater {
            model: root.inventory.devices
            Action {
              required property var modelData
              text: modelData.name + " · " + modelData.ip + (modelData.reachable === false ? " · no route" : "")
              selected: root.selected === modelData.id
              onClicked: { root.selected = modelData.id; content.forceActiveFocus() }
            }
          }
          Label {
            width: nearby.width
            visible: root.inventory.devices.length === 0
            text: root.inventory.discovery_running === false
              ? "LAN discovery service is not running (omarchy-glide-discovery.service)."
              : "No other active Glide sessions found. Install Glide and log in on each machine, or use Add by address for another subnet."
          }
        }
        Column {
          id: logList
          visible: root.activeTab === "log"
          width: parent.width
          spacing: Style.space(3)
          Repeater {
            model: (root.daemonState.handoff_log || []).slice().reverse()
            Label {
              required property var modelData
              width: logList.width
              font.pixelSize: Style.font.caption
              color: Qt.alpha(Commons.Color.foreground, 0.8)
              text: new Date(modelData.ts * 1000).toLocaleTimeString() + "  ·  " + modelData.event + (modelData.peer ? ("  (" + modelData.peer + (modelData.edge ? " / " + modelData.edge : "") + ")") : "")
            }
          }
          Label {
            width: logList.width
            visible: (root.daemonState.handoff_log || []).length === 0
            font.pixelSize: Style.font.caption
            color: Qt.alpha(Commons.Color.foreground, 0.6)
            text: "No handoff events recorded yet."
          }
        }
        Column {
          id: snapList
          visible: root.activeTab === "snapshots"
          width: parent.width
          spacing: Style.space(4)
          Repeater {
            model: root.snapshots
            RowLayout {
              required property var modelData
              width: snapList.width
              Label {
                Layout.fillWidth: true
                font.pixelSize: Style.font.caption
                text: new Date(modelData.ts * 1000).toLocaleString() + "  ·  " + modelData.machines + " machine(s)  ·  " + modelData.sha256
              }
              Action { text: "Restore"; enabled: !root.busy; onClicked: root.restoreSnapshot(modelData.name) }
            }
          }
          Label {
            width: snapList.width
            visible: root.snapshots.length === 0
            font.pixelSize: Style.font.caption
            color: Qt.alpha(Commons.Color.foreground, 0.6)
            text: "No saved layout snapshots yet."
          }
        }
      }
      RowLayout {
        Layout.fillWidth: true
        Label { Layout.fillWidth: true; text: "Pairing uses your SSH login and installs Glide on the remote Omarchy desktop.\nPhysical input returns home and centers the pointer. Emergency return: left Ctrl + left Shift + Esc."; color: Qt.alpha(Commons.Color.foreground, 0.7); font.pixelSize: Style.font.caption }
        Action { text: "Add selected"; enabled: !!root.selectedMachine && !root.selectedInLayout && root.draft.length < 9 && !root.busy; onClicked: root.addSelected() }
      }
      Label {
        visible: root.bannerText !== ""; Layout.fillWidth: true
        text: root.bannerText; color: root.bannerFailed ? Commons.Color.urgent : Commons.Color.accent
        font.pixelSize: Style.font.caption
        maximumLineCount: 3
        elide: Text.ElideRight
      }
      RowLayout {
        Layout.fillWidth: true
        Label { text: "◉  PHYSICAL INPUT PRIORITY    ·    " + root.draft.length + " / 9 MACHINES"; font.pixelSize: Style.font.caption; color: Qt.alpha(Commons.Color.foreground, 0.6) }
        Item { Layout.fillWidth: true }
        Action { text: "Reset draft"; enabled: root.dirty && !root.busy; onClicked: root.reloadDraft() }
        Action { text: apply.running ? "Applying…" : "Apply layout"; enabled: root.dirty && !root.busy; onClicked: root.saveLayout() }
        Action { text: "Close"; enabled: !apply.running; onClicked: root.close() }
      }
    }
  }
}

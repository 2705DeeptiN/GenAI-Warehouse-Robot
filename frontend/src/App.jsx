import React, { useEffect, useMemo, useRef, useState } from "react";

const EMPTY_STATE = {
  warehouse: { id: "", name: "", width: 0, height: 0, charge_target_percent: 100, state_version: 0 },
  cells: [],
  robots: [],
  packages: [],
  charging_stations: [],
  active_missions: [],
};

const EMPTY_HISTORY = { dynamic_events: [], execution_events: [] };
const ROBOT_COLORS = ["#0f766e", "#c2410c", "#7c3aed", "#0369a1", "#be123c"];
const DEFAULT_WAREHOUSE_SETUP = Object.freeze({ seed: 42, shelf_ratio: 0.18, charge_target_percent: 100 });
const RECOVERY_PREVIEW_DURATION_MS = 15000;

function pretty(value) {
  return String(value || "").replaceAll("_", " ").toLowerCase().replace(/(^|\s)\S/g, (letter) => letter.toUpperCase());
}

function formatTime(value) {
  if (!value) return "--";
  return new Date(value).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

function formatLocation(location) {
  return location ? `(${location.x}, ${location.y})` : "--";
}

function formatNumber(value, digits = 1) {
  if (value == null || Number.isNaN(Number(value))) return "--";
  return Number(value).toFixed(digits).replace(/\.0$/, "");
}

function apiErrorMessage(detail, fallback) {
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    return detail.map((item) => {
      const field = item?.loc?.filter((part) => part !== "body").join(" ");
      return `${field ? `${pretty(field)}: ` : ""}${item?.msg || "Invalid value"}`;
    }).join(" ");
  }
  if (detail && typeof detail === "object") return detail.message || JSON.stringify(detail);
  return fallback;
}

function statusTone(value) {
  const text = String(value || "").toLowerCase();
  if (["valid", "available", "delivered", "completed", "ready", "resumed", "moved"].some((item) => text.includes(item))) return "good";
  if (["invalid", "failed", "paused", "fault", "error", "infeasible", "offline"].some((item) => text.includes(item))) return "bad";
  if (["busy", "executing", "planning", "replanning", "reserved"].some((item) => text.includes(item))) return "warn";
  return "neutral";
}

function Badge({ children }) {
  return <span className={`badge ${statusTone(children)}`}>{pretty(children)}</span>;
}

function Empty({ title, detail }) {
  return <div className="empty-state"><strong>{title}</strong><span>{detail}</span></div>;
}

function App() {
  const apiBase = import.meta.env.VITE_API_BASE_URL || "http://127.0.0.1:8000";
  const [warehouseId, setWarehouseId] = useState("");
  const [page, setPage] = useState("setup");
  const [plannerMode, setPlannerMode] = useState("test");
  const [state, setState] = useState(EMPTY_STATE);
  const [missions, setMissions] = useState([]);
  const [history, setHistory] = useState(EMPTY_HISTORY);
  const [warehouses, setWarehouses] = useState([]);
  const [selectedWarehouseId, setSelectedWarehouseId] = useState("");
  const [deleteCandidateId, setDeleteCandidateId] = useState("");
  const [warehouseForm, setWarehouseForm] = useState({
    name: "",
    width: "",
    height: "",
    robot_count: "",
    package_count: "",
    charging_station_count: "",
  });
  const [selectedMissionId, setSelectedMissionId] = useState("");
  const [selectedRobotId, setSelectedRobotId] = useState("");
  const [batteryOverride, setBatteryOverride] = useState("");
  const [selectedPackageId, setSelectedPackageId] = useState("");
  const [selectedStationId, setSelectedStationId] = useState("");
  const [packageForm, setPackageForm] = useState({
    reference: "",
    pickup_x: "",
    pickup_y: "",
  });
  const [priority, setPriority] = useState("normal");
  const [instruction, setInstruction] = useState("");
  const [instructionEdited, setInstructionEdited] = useState(false);
  const [planResult, setPlanResult] = useState(null);
  const [planVersionId, setPlanVersionId] = useState("");
  const [validation, setValidation] = useState(null);
  const [pathData, setPathData] = useState(null);
  const [recoveryEvents, setRecoveryEvents] = useState([]);
  const [recoveryRoutePreview, setRecoveryRoutePreview] = useState(null);
  const [liveFeedback, setLiveFeedback] = useState(null);
  const [uiEvents, setUiEvents] = useState([]);
  const [selectedCell, setSelectedCell] = useState(null);
  const [notice, setNotice] = useState({ kind: "neutral", text: "" });
  const [busy, setBusy] = useState(false);
  const [planningInProgress, setPlanningInProgress] = useState(false);
  const [autoRunning, setAutoRunning] = useState(false);
  const [autoEvents, setAutoEvents] = useState(false);
  const [autoEventSeconds, setAutoEventSeconds] = useState("");
  const [automaticStepMs] = useState(2200);
  const [zoom, setZoom] = useState(1);
  const canvasRef = useRef(null);
  const automaticStepLock = useRef(false);
  const noticeTimer = useRef(null);
  const feedbackTimer = useRef(null);
  const feedbackQueue = useRef([]);
  const feedbackQueueActive = useRef(false);
  const recoveryPreviewTimer = useRef(null);

  const selectedMission = useMemo(() => missions.find((mission) => mission.id === selectedMissionId) || null, [missions, selectedMissionId]);
  const selectedRobot = useMemo(() => state.robots.find((robot) => robot.id === selectedRobotId) || null, [state.robots, selectedRobotId]);
  const selectedPackage = useMemo(() => state.packages.find((item) => item.id === selectedPackageId) || null, [state.packages, selectedPackageId]);
  const selectedStation = useMemo(() => state.charging_stations.find((station) => station.id === selectedStationId) || null, [state.charging_stations, selectedStationId]);
  const cellSize = Math.max(34, Math.min(58, 46 * zoom));

  async function request(path, options = {}) {
    const response = await fetch(`${apiBase.replace(/\/$/, "")}${path}`, { headers: { "Content-Type": "application/json", ...(options.headers || {}) }, ...options });
    const body = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(apiErrorMessage(body.detail, `Request failed with ${response.status}`));
    return body;
  }

  function notify(text, kind = "neutral") {
    if (noticeTimer.current) window.clearTimeout(noticeTimer.current);
    setNotice({ text, kind });
    noticeTimer.current = window.setTimeout(() => setNotice({ text: "", kind: "neutral" }), 3000);
  }

  function publishFeedback({ title, detail, tone = "neutral", robotId = null, location = null, duration = 3000 }) {
    const event = { id: `${Date.now()}-${Math.random()}`, title, detail, tone, robotId, location, time: new Date().toISOString() };
    setUiEvents((current) => [event, ...current].slice(0, 30));
    setLiveFeedback(event);
    if (feedbackTimer.current) window.clearTimeout(feedbackTimer.current);
    feedbackTimer.current = window.setTimeout(() => setLiveFeedback(null), duration);
  }

  function publishFeedbackNow(message) {
    feedbackQueue.current = [];
    feedbackQueueActive.current = false;
    publishFeedback(message);
  }

  function queueFeedback(message) {
    feedbackQueue.current.push(message);
    if (feedbackQueueActive.current) return;
    feedbackQueueActive.current = true;
    const showNext = () => {
      const next = feedbackQueue.current.shift();
      if (!next) {
        feedbackQueueActive.current = false;
        return;
      }
      const duration = next.duration || 3000;
      publishFeedback({ ...next, duration });
      window.setTimeout(showNext, duration);
    };
    showNext();
  }

  function robotName(robotId) {
    const index = state.robots.findIndex((robot) => robot.id === robotId);
    return index >= 0 ? `Robot R${index + 1}` : "Robot";
  }

  function routeEnergySummary(candidates = []) {
    const visible = candidates.map((candidate) => `${candidate.label}: ${formatNumber(candidate.energy_cost, 2)} energy, feasible`);
    return visible.join(" | ");
  }

  function selectedRouteLabel(candidates = []) {
    return (candidates.find((candidate) => candidate.selected) || candidates[0])?.label || "the best route";
  }

  function routeSelectionDetail(candidates = []) {
    const selected = candidates.find((candidate) => candidate.selected) || candidates[0];
    if (!selected) return "The robot will remain stopped because no feasible route was found.";
    const leastEnergy = candidates.every((candidate) => Number(selected.energy_cost) <= Number(candidate.energy_cost) + 1e-9);
    const reason = leastEnergy ? "it uses the least energy" : "it has the lowest energy-and-risk score";
    return `${selected.label} is efficient because ${reason} (${formatNumber(selected.energy_cost, 2)} energy). Selecting ${selected.label}; movement will continue on this route.`;
  }

  function queueRouteAnalysisFeedback(robotId, reason = "", finalDetail = "", detectionTitle = null, detectionDetail = null, candidates = []) {
    const normalized = String(reason || "").toLowerCase();
    const routeSearchTitle = candidates.length > 1 ? "Multiple feasible paths found" : "Feasible alternative path found";
    if (detectionTitle) queueFeedback({ title: detectionTitle, detail: detectionDetail || "A live warehouse change was detected near the robot's route.", tone: "warn", robotId });
    queueFeedback({ title: "Finding feasible paths", detail: "The robot is stopped briefly while safe alternatives are calculated from its current position.", tone: "info", robotId, duration: 3200 });
    queueFeedback({ title: routeSearchTitle, detail: routeEnergySummary(candidates) || "The planner is comparing alternative safe routes from the robot's current position.", tone: "info", robotId, duration: 4600 });
    if (normalized.includes("no safe") || normalized.includes("no path") || normalized.includes("unreachable")) {
      queueFeedback({ title: "No safe replacement path", detail: reason || "The robot must remain stopped until a safe route is available.", tone: "bad", robotId });
    } else if (finalDetail) {
      queueFeedback({ title: `Selecting ${selectedRouteLabel(candidates)}`, detail: routeSelectionDetail(candidates) || finalDetail, tone: "good", robotId, duration: 4200 });
    }
  }

  function recordSimulationFeedback(result) {
    const reason = result.validation ? safetyMessage(result.validation) : result.message;
    const pathIssue = result.validation?.violations?.some((item) => ["PATH_FEASIBILITY", "STATE_VERSION"].includes(item.constraint_type)) || /route is blocked|unsafe/i.test(reason || "");
    const batteryIssue = result.validation?.violations?.some((item) => item.constraint_type === "BATTERY") || /battery is insufficient/i.test(reason || "");
    if (result.status === "PAUSED") {
      if (batteryIssue) {
        queueFeedback({ title: "Robot needs charging", detail: "The battery constraint failed, so the simulator is checking the nearest safe charging stop.", tone: "warn", robotId: result.robot_id });
      } else if (pathIssue) {
        const restricted = /restricted/i.test(reason || "");
        const detectionTitle = restricted ? "Restricted area found" : "Obstacle found";
        queueRouteAnalysisFeedback(result.robot_id, reason, "The robot can continue on the revised safe route.", detectionTitle, restricted ? "A restricted cell was found on the robot's route." : "An obstacle or unsafe cell was found on the robot's route.", result.route_candidates || []);
      } else {
        queueFeedback({ title: "Mission paused", detail: reason || "The current mission needs attention.", tone: "warn", robotId: result.robot_id });
      }
    } else if (result.status === "COMPLETED") {
      queueFeedback({ title: "Package delivered", detail: "The robot reached the destination and dropped off the package.", tone: "good", robotId: result.robot_id });
    } else if (result.status === "EVENT_RECORDED") {
      const eventSummary = `${result.event_type || ""} ${result.message || ""}`;
      const title = /PICKUP_SUCCESS/i.test(eventSummary) ? "Package picked up"
        : /MOVE_PROGRESS/i.test(eventSummary) || /moved exactly one grid cell/i.test(eventSummary) ? "Robot moved"
          : /ARRIVED_DESTINATION/i.test(eventSummary) ? "Destination reached"
            : /DROPOFF_SUCCESS/i.test(eventSummary) ? "Package delivered"
              : /CHARGE_STARTED/i.test(eventSummary) || /charging started/i.test(eventSummary) ? "Charging started"
                : /CHARGE_COMPLETED/i.test(eventSummary) || /charging completed/i.test(eventSummary) ? "Battery recharged"
                  : "Mission event recorded";
      const detail = title === "Package picked up" ? "The robot collected the package and is continuing along the validated route."
        : title === "Robot moved" ? "The robot advanced one validated cell on its route."
          : title === "Destination reached" ? "The robot reached the delivery point and is preparing the drop-off."
            : title === "Package delivered" ? "The robot reached the destination and dropped off the package."
              : title === "Charging started" ? "The robot reached an approved charging point and is restoring its battery."
                : title === "Battery recharged" ? "The robot reached the charging point and restored enough battery to continue." : result.message;
      queueFeedback({ title, detail, tone: title === "Package delivered" ? "good" : "neutral", robotId: result.robot_id });
    }
  }

  function safetyMessage(result) {
    const violations = result?.violations || [];
    const message = violations.map((item) => constraintExplanation(item)).filter(Boolean).join(" ") || result?.message || "The current plan needs attention.";
    if (violations.some((item) => /stale warehouse state|dropoff location does not match|state version/i.test(item.reason || ""))) {
      return `${message} Create a fresh safe plan before starting again.`;
    }
    return message;
  }

  function constraintExplanation(violation) {
    if (!violation?.reason) return "";
    const explanations = {
      ACTION_VALIDITY: "Action validity constraint failed",
      BATTERY: "Battery constraint failed: the robot does not have enough charge to complete the required movement",
      COLLISION: "Collision constraint failed",
      PATH_FEASIBILITY: "Path feasibility constraint failed",
      PRIORITY: "Priority constraint failed",
      SAFETY: "Safety constraint failed",
      STATE_VERSION: "Warehouse state constraint failed",
    };
    const label = explanations[violation.constraint_type] || `${pretty(violation.constraint_type)} constraint failed`;
    if (violation.constraint_type === "BATTERY") return `${label}. ${violation.reason}`;
    return `${label}: ${violation.reason}`;
  }

  function feedbackForReason(reason, fallback = "The operation could not continue.") {
    const detail = String(reason || fallback);
    const normalized = detail.toLowerCase();
    let title = "Plan needs attention";
    if (normalized.includes("battery constraint failed")) {
      title = "Battery constraint failed";
    } else if (normalized.includes("path feasibility constraint failed")) {
      title = "Path feasibility constraint failed";
    } else if (normalized.includes("collision constraint failed")) {
      title = "Collision constraint failed";
    } else if (normalized.includes("safety constraint failed")) {
      title = "Safety constraint failed";
    } else if (normalized.includes("priority constraint failed")) {
      title = "Priority constraint failed";
    } else if (normalized.includes("action validity constraint failed")) {
      title = "Action validity constraint failed";
    } else if (normalized.includes("warehouse state constraint failed")) {
      title = "Warehouse state constraint failed";
    } else if (normalized.includes("destination") && (normalized.includes("obstacle") || normalized.includes("blocked") || normalized.includes("restricted"))) {
      title = "Destination cannot be delivered to";
    } else if (normalized.includes("no safe") || normalized.includes("no path") || normalized.includes("route exists") || normalized.includes("unreachable")) {
      title = "No safe path found";
    } else if (normalized.includes("outside") && normalized.includes("warehouse")) {
      title = "Destination is outside the warehouse";
    } else if (normalized.includes("battery")) {
      title = "Battery is not sufficient";
    } else if (normalized.includes("robot")) {
      title = "Robot cannot take this delivery";
    } else if (normalized.includes("clarif") || normalized.includes("destination coordinates")) {
      title = "More delivery details are needed";
    }
    return { title, detail, tone: "warn" };
  }

  function buildInstruction(packageRecord = selectedPackage, level = priority) {
    if (!packageRecord) return "";
    const hasDeliveryDestination = packageRecord.destination
      && (packageRecord.destination.x !== packageRecord.pickup_location?.x || packageRecord.destination.y !== packageRecord.pickup_location?.y);
    return hasDeliveryDestination
      ? `Please deliver the selected package${level === "urgent" ? " urgently" : ""} to (${packageRecord.destination.x}, ${packageRecord.destination.y})`
      : `Please deliver the selected package${level === "urgent" ? " urgently" : ""}`;
  }

  function choosePackage(id) {
    setSelectedPackageId(id);
    setInstructionEdited(false);
    setInstruction(buildInstruction(state.packages.find((item) => item.id === id), priority));
  }

  function choosePriority(value) {
    setPriority(value);
    if (value === "urgent") setSelectedRobotId("");
    setInstructionEdited(false);
    setInstruction(buildInstruction(selectedPackage, value));
  }

  function updateWarehouseField(field, value) {
    setWarehouseForm((current) => ({ ...current, [field]: value }));
  }

  function updatePackageField(field, value) {
    setPackageForm((current) => ({ ...current, [field]: value }));
  }

  async function loadWarehouses() {
    try {
      setWarehouses(await request("/warehouses"));
    } catch (error) {
      notify(`Could not load warehouses: ${error.message}`, "bad");
    }
  }

  function resetMissionView() {
    setSelectedMissionId("");
    setPlanResult(null);
    setPlanVersionId("");
    setValidation(null);
    setPathData(null);
    setRecoveryEvents([]);
    setRecoveryRoutePreview(null);
    setLiveFeedback(null);
    if (recoveryPreviewTimer.current) window.clearTimeout(recoveryPreviewTimer.current);
    feedbackQueue.current = [];
    feedbackQueueActive.current = false;
    setAutoRunning(false);
    setInstruction("");
    setInstructionEdited(false);
  }

  async function switchWarehouse(id) {
    if (!id || id === warehouseId) return;
    setBusy(true);
    resetMissionView();
    try {
      await loadState(id);
      setPage("mission");
      notify("Warehouse switched. All map and mission data now come from the selected warehouse.", "good");
    } finally {
      setBusy(false);
    }
  }

  async function resetWarehouse() {
    if (!warehouseId) return notify("Create a warehouse first.", "bad");
    setBusy(true);
    setAutoRunning(false);
    try {
      const result = await request(`/warehouses/${warehouseId}/reset`, { method: "POST" });
      resetMissionView();
      await loadState(warehouseId, true);
      notify(result.message, "good");
    } catch (error) {
      notify(`Reset failed: ${error.message}`, "bad");
    } finally {
      setBusy(false);
    }
  }

  function requestDeleteWarehouse(id) {
    const target = warehouses.find((warehouse) => warehouse.id === id);
    if (!id || !target) return notify("Choose a warehouse before deleting it.", "bad");
    setDeleteCandidateId(id);
  }

  async function deleteWarehouse(id = deleteCandidateId || warehouseId) {
    const target = warehouses.find((warehouse) => warehouse.id === id);
    if (!id || !target) return notify("Choose a warehouse before deleting it.", "bad");
    setBusy(true);
    setAutoRunning(false);
    try {
      const result = await request(`/warehouses/${id}`, { method: "DELETE" });
      await loadWarehouses();
      setSelectedWarehouseId("");
      setDeleteCandidateId("");
      if (id === warehouseId) {
        resetMissionView();
        setWarehouseId("");
        setState(EMPTY_STATE);
        setMissions([]);
        setHistory(EMPTY_HISTORY);
        setPage("setup");
      }
      notify(result.message, "good");
    } catch (error) {
      notify(`Delete failed: ${error.message}`, "bad");
    } finally {
      setBusy(false);
    }
  }

  async function loadState(id = warehouseId, quiet = false) {
    if (!id) return;
    try {
      const [nextState, nextMissions, nextHistory] = await Promise.all([request(`/warehouses/${id}/state`), request(`/warehouses/${id}/missions`), request(`/warehouses/${id}/events`)]);
      setState(nextState);
      setWarehouseId(id);
      setMissions(nextMissions);
      setHistory(nextHistory);
      setSelectedMissionId((current) => current && nextMissions.some((mission) => mission.id === current) ? current : (nextMissions.find((mission) => !["DELIVERED", "CANCELLED"].includes(mission.status))?.id || ""));
      setSelectedRobotId((current) => current && nextState.robots.some((robot) => robot.id === current) ? current : (nextState.robots[0]?.id || ""));
      setSelectedPackageId((current) => current && nextState.packages.some((item) => item.id === current) ? current : (nextState.packages.find((item) => item.status !== "DELIVERED")?.id || nextState.packages[0]?.id || ""));
      setSelectedStationId((current) => current && nextState.charging_stations.some((station) => station.id === current) ? current : (nextState.charging_stations[0]?.id || ""));
      if (!quiet) notify(`Warehouse is ready. State version ${nextState.warehouse.state_version}.`, "good");
    } catch (error) { notify(`Could not load the warehouse: ${error.message}`, "bad"); }
  }

  async function createPackage() {
    if (!warehouseId) return notify("Create a warehouse first.", "bad");
    const required = [packageForm.reference, packageForm.pickup_x, packageForm.pickup_y];
    if (required.some((value) => String(value).trim() === "")) {
      return notify("Enter the package reference and pickup coordinates.", "bad");
    }
    const payload = {
      reference: packageForm.reference.trim(),
      pickup_location: { x: Number(packageForm.pickup_x), y: Number(packageForm.pickup_y) },
    };
    if (![payload.pickup_location.x, payload.pickup_location.y].every(Number.isInteger)) {
      return notify("Pickup coordinates must be whole numbers inside the map.", "bad");
    }
    setBusy(true);
    try {
      const created = await request(`/warehouses/${warehouseId}/packages`, { method: "POST", body: JSON.stringify(payload) });
      await loadState(warehouseId, true);
      setSelectedPackageId(created.id);
      setInstructionEdited(false);
      setInstruction(buildInstruction(created, priority));
      setPackageForm({ reference: "", pickup_x: "", pickup_y: "" });
      notify(`${created.reference} was added to this warehouse.`, "good");
    } catch (error) {
      notify(`Package could not be added: ${error.message}`, "bad");
    } finally {
      setBusy(false);
    }
  }

  async function loadMissionDetails(id = selectedMissionId) {
    if (!id || !warehouseId) return;
    try {
      const [context, versions, recoveries] = await Promise.all([request(`/missions/${id}/context`), request(`/missions/${id}/plan-versions`), request(`/missions/${id}/recovery-events`)]);
      const latest = versions.at(-1);
      setRecoveryEvents(recoveries);
      setPlanVersionId((current) => current || latest?.id || "");
      setPlanResult((current) => current?.mission_id === id ? current : latest ? { ...latest, status: "READY", retrieved_rules: latest.retrieved_rules || context.retrieved_policies || [] } : null);
      const mission = missions.find((item) => item.id === id);
      const robotId = mission?.assigned_robot_id || selectedRobotId;
      const robot = state.robots.find((item) => item.id === robotId);
      if (mission && robot) {
        const destination = ["CREATED", "ASSIGNED", "READY"].includes(mission.execution_state) ? mission.pickup_location : mission.destination;
        const route = await request("/path/calculate", { method: "POST", body: JSON.stringify({ warehouse_id: warehouseId, robot_id: robotId, start: robot.location, destination, allow_alternatives: true }) });
        setPathData(route);
        if (route.status !== "FOUND") publishFeedbackNow({ ...feedbackForReason(route.reason, "No safe route is available for this mission."), robotId });
      }
    } catch (error) {
      publishFeedbackNow({ ...feedbackForReason(error.message, "The mission details could not be checked."), robotId: selectedRobotId || null });
    }
  }

  function routeCandidatesForDisplay() {
    return recoveryRoutePreview?.route_candidates || [];
  }

  function showRecoveryRoutePreview(preview, robotId, message, shouldResume) {
    const candidates = preview?.route_candidates || [];
    if (!candidates.length) return;
    if (recoveryPreviewTimer.current) window.clearTimeout(recoveryPreviewTimer.current);
    setRecoveryRoutePreview(preview);
    setAutoRunning(false);
    queueRouteAnalysisFeedback(
      robotId,
      message,
      routeSelectionDetail(candidates),
      "Obstacle found",
      "The current route is obstructed. Safe alternatives are being calculated from the robot's current position.",
      candidates,
    );
    recoveryPreviewTimer.current = window.setTimeout(() => {
      setRecoveryRoutePreview(null);
      if (shouldResume) setAutoRunning(true);
    }, RECOVERY_PREVIEW_DURATION_MS);
  }

  async function createWarehouse() {
    const requiredText = ["name", "width", "height", "robot_count", "package_count", "charging_station_count"];
    if (requiredText.some((field) => String(warehouseForm[field]).trim() === "")) {
      return notify("Enter every warehouse setup value before creating it.", "bad");
    }
    const values = { ...Object.fromEntries(Object.entries(warehouseForm).map(([key, value]) => [key, key === "name" ? value.trim() : Number(value)])), ...DEFAULT_WAREHOUSE_SETUP };
    const wholeNumberFields = ["width", "height", "robot_count", "package_count", "charging_station_count"];
    if (wholeNumberFields.some((field) => !Number.isInteger(values[field]))) {
      return notify("Width, height, robot count, package count, and charging station count must be whole numbers.", "bad");
    }
    if (values.width <= 2 || values.height <= 2 || values.robot_count < 1 || values.package_count < 0 || values.charging_station_count < 1 || values.charge_target_percent <= 0 || values.charge_target_percent > 100) {
      return notify("Use valid dimensions and non-negative entity counts.", "bad");
    }
    setBusy(true);
    setAutoRunning(false);
    try {
      const result = await request("/warehouses/generate", { method: "POST", body: JSON.stringify(values) });
      setWarehouseId(result.warehouse.id);
      setSelectedMissionId("");
      setPlanResult(null);
      setPlanVersionId("");
      setValidation(null);
      setInstructionEdited(false);
      await loadState(result.warehouse.id);
      await loadWarehouses();
      setPage("mission");
      notify("Warehouse created from your setup. Choose a package and robot to begin.", "good");
    } catch (error) { notify(`Could not create the warehouse: ${error.message}`, "bad"); } finally { setBusy(false); }
  }

  function startWarehouseSetup() {
    setPage("setup");
    setWarehouseId("");
    setSelectedWarehouseId("");
    setDeleteCandidateId("");
    setState(EMPTY_STATE);
    setMissions([]);
    setHistory(EMPTY_HISTORY);
    setSelectedMissionId("");
    setPlanResult(null);
    setPlanVersionId("");
    setValidation(null);
    setPathData(null);
    setAutoRunning(false);
    setInstruction("");
    setSelectedCell(null);
    notify("Enter the warehouse values to begin.", "neutral");
  }

  function startNewMission() {
    setSelectedMissionId("");
    setPlanResult(null);
    setPlanVersionId("");
    setValidation(null);
    setPathData(null);
    setRecoveryEvents([]);
    setPriority("normal");
    setInstructionEdited(false);
    setInstruction(buildInstruction(selectedPackage, "normal"));
    notify("New mission form is ready.", "neutral");
  }

  function hasValidSelectedPlan() {
    return Boolean(
      selectedMission
      && selectedMission.current_plan_version_id
      && validation?.status === "VALID"
      && validation.mission_id === selectedMission.id,
    );
  }

  function selectMission(id) {
    setSelectedMissionId(id);
    setPlanResult(null);
    setValidation(null);
    setPathData(null);
    setAutoRunning(false);
    const mission = missions.find((item) => item.id === id);
    if (mission?.assigned_robot_id) setSelectedRobotId(mission.assigned_robot_id);
    if (mission) setPriority(mission.priority >= 8 ? "urgent" : "normal");
    setPlanVersionId(mission?.current_plan_version_id || "");
  }

  async function planMission() {
    if (!warehouseId) return notify("Create a warehouse first.", "bad");
    if (!selectedPackage) return notify("Choose a package first.", "bad");
    if (selectedPackage.status === "DELIVERED") return notify("That package is already delivered. Choose another package.", "bad");
    setPlanningInProgress(true);
    setBusy(true);
    queueFeedback({
      title: "Reading the delivery request",
      detail: "Turning your instruction into pickup, movement and drop-off actions.",
      tone: "info",
      robotId: selectedRobotId || null,
    });
    queueFeedback({
      title: "Gathering warehouse context",
      detail: "RAG is matching the current safety, battery and operating rules to this delivery.",
      tone: "info",
      robotId: selectedRobotId || null,
    });
    queueFeedback({
      title: "Planning robot actions",
      detail: plannerMode === "real"
        ? "GPT-4o is turning the request into pickup, movement and drop-off steps."
        : "The structured language planner is turning the request into pickup, movement and drop-off steps.",
      tone: "info",
      robotId: selectedRobotId || null,
    });
    try {
        const plannedInstruction = instruction || buildInstruction();
        const isUrgent = priority === "urgent";
        const payload = {
          warehouse_id: warehouseId,
          instruction: plannedInstruction,
          package_id: selectedPackage.id,
          robot_id: isUrgent ? null : (selectedRobotId || null),
          priority: isUrgent ? 10 : 0,
        };
      // Never reuse an old mission when the operator has selected a different
      // package or destination. The planner must receive one coherent job.
      const missionMatchesSelection = selectedMission
        && selectedMission.package_id === selectedPackage.id
        && selectedMission.destination?.x === selectedPackage.destination.x
        && selectedMission.destination?.y === selectedPackage.destination.y;
      // A new mission may join an automatic run. Replanning the active mission
      // still pauses the run until its replacement has passed validation.
      if (!autoRunning || missionMatchesSelection) setAutoRunning(false);
      if (selectedMissionId && missionMatchesSelection) {
        payload.mission_id = selectedMissionId;
      } else if (selectedMissionId) {
        setSelectedMissionId("");
        setPlanVersionId("");
        setValidation(null);
      }
      let result = await request("/planning/mission", { method: "POST", body: JSON.stringify(payload) });
      setPlanResult(result);
      setPlanVersionId(result.plan_version_id || "");
      setValidation(null);
      if (result.mission_id) setSelectedMissionId(result.mission_id);
      const robotForMission = priority === "urgent"
        ? (result.plan?.robot_id || result.extracted_intent?.robot_id || state.robots.find((robot) => robot.status === "AVAILABLE")?.id)
        : (selectedRobotId || result.plan?.robot_id || state.robots[0]?.id);
      if (robotForMission) setSelectedRobotId(robotForMission);
      const existingMission = missions.find((mission) => mission.id === result.mission_id);
      if (result.status === "READY" && result.mission_id && robotForMission && !existingMission?.assigned_robot_id) {
        await request(`/missions/${result.mission_id}/assign`, { method: "POST", body: JSON.stringify({ robot_id: robotForMission }) });
        result = await request("/planning/mission", { method: "POST", body: JSON.stringify({ ...payload, mission_id: result.mission_id }) });
        setPlanResult(result);
        setPlanVersionId(result.plan_version_id || "");
      }
      if (result.status === "READY") {
        queueFeedback({ title: "Checking safe movement", detail: "A* is finding a walkable route while battery, priority and collision rules are checked.", tone: "info", robotId: robotForMission || null });
      }
      await loadState(warehouseId, true);
      if (result.status === "READY" && result.plan_version_id && result.mission_id) {
        const checked = await validatePlanVersion(result.plan_version_id, result.mission_id, robotForMission);
        notify(checked.status === "VALID" ? "Plan created and safety checked. Start delivery when ready." : `Plan needs attention: ${safetyMessage(checked)}`, checked.status === "VALID" ? "good" : "bad");
      } else {
        const reason = [...(result.clarification_questions || []), ...(result.contradictions || [])].join(" ");
        publishFeedbackNow({ ...feedbackForReason(reason, `${pretty(result.status)}: the delivery cannot be planned yet.`), robotId: robotForMission || selectedRobotId || null });
        notify(`${pretty(result.status)}: ${reason}`, "warn");
      }
    } catch (error) { publishFeedbackNow({ ...feedbackForReason(error.message, "The planner could not create a safe delivery plan."), tone: "bad", robotId: selectedRobotId || null }); notify(`Planning failed: ${error.message}`, "bad"); } finally { setPlanningInProgress(false); setBusy(false); }
  }

  async function validatePlanVersion(versionId, missionId, robotId) {
    queueFeedback({ title: "Checking the route", detail: "The warehouse rules are checking path, battery, priority and safety before movement.", tone: "info", robotId: robotId || null });
    try {
      const result = await request("/constraints/validate", { method: "POST", body: JSON.stringify({ warehouse_id: warehouseId, mission_id: missionId, robot_id: robotId, plan_version_id: versionId }) });
      setValidation(result);
      if (result.status === "VALID") {
        queueFeedback({ title: "Route is safe", detail: "The path, battery, priority and safety checks all passed.", tone: "good", robotId: robotId || null });
      } else {
        publishFeedbackNow({ ...feedbackForReason(safetyMessage(result), "The route did not pass safety checks."), robotId: robotId || null });
      }
      return result;
    } catch (error) {
      publishFeedbackNow({ ...feedbackForReason(error.message, "The route check could not finish."), tone: "bad", robotId: robotId || null });
      throw error;
    }
  }

  async function stepAllMissions() {
    if (!warehouseId) return notify("Create a warehouse first.", "bad");
    const active = missions.filter((mission) => (
      mission.assigned_robot_id
      && mission.current_plan_version_id
      && !["DELIVERED", "CANCELLED"].includes(mission.status)
    ));
    if (!active.length) return notify("Create and assign at least one safe mission first.", "bad");
    const previousPlans = new Map(active.map((mission) => [mission.id, mission.current_plan_version_id]));
    try {
      const result = await request("/simulation/tick", {
        method: "POST",
        body: JSON.stringify({ warehouse_id: warehouseId, mission_ids: active.map((mission) => mission.id) }),
      });
      const selectedResult = result.results.find((item) => item.mission_id === selectedMissionId);
      if (selectedResult?.plan_version_id) setPlanVersionId(selectedResult.plan_version_id);
      if (selectedResult) setValidation(selectedResult.validation || null);
      if (selectedResult?.path?.length) {
        setPathData({
          status: "FOUND",
          warehouse_id: warehouseId,
          robot_id: selectedResult.robot_id,
          state_version: selectedResult.state_version,
          path: selectedResult.path,
          route_candidates: selectedResult.route_candidates || [],
          selected_route_label: selectedResult.selected_route_label || null,
        });
      }
      const changedRoute = result.results.find((item) => previousPlans.get(item.mission_id) !== item.plan_version_id);
      const paused = result.results.find((item) => item.status === "PAUSED");
      await loadState(warehouseId, true);
      if (changedRoute) {
        const mission = active.find((item) => item.id === changedRoute.mission_id);
        let latestRecovery = null;
        try {
          const recoveries = await request(`/missions/${changedRoute.mission_id}/recovery-events`);
          setRecoveryEvents(recoveries);
          latestRecovery = recoveries.at(-1) || null;
        } catch (_error) {
          latestRecovery = null;
        }
        showRecoveryRoutePreview({
          route_candidates: latestRecovery?.details?.route_candidates || changedRoute.route_candidates || [],
          original_route: latestRecovery?.original_route || [],
          new_route: latestRecovery?.new_route || changedRoute.path || [],
        }, changedRoute.robot_id, changedRoute.message, autoRunning);
        notify(`Route changed for ${mission?.id.slice(0, 8) || "mission"}: ${changedRoute.message}`, "warn");
      } else if (paused) {
        recordSimulationFeedback(paused);
        notify(`Robot paused: ${paused.validation ? safetyMessage(paused.validation) : paused.message}`, "warn");
      } else if (result.results.every((item) => ["PAUSED", "COMPLETED"].includes(item.status))) {
        setAutoRunning(false);
        notify("All active missions are paused or complete.", "neutral");
      }
    } catch (error) {
      setAutoRunning(false);
      publishFeedbackNow({ ...feedbackForReason(error.message, "Movement could not continue."), tone: "bad", robotId: selectedMission?.assigned_robot_id || selectedRobotId || null });
      notify(`Movement stopped: ${error.message}`, "bad");
    }
  }

  async function startAutomaticMovement() {
    if (!hasValidSelectedPlan()) return notify("Create and safety-check a valid plan before starting delivery.", "bad");
    const readyCount = missions.filter((mission) => (
      mission.assigned_robot_id
      && mission.current_plan_version_id
      && !["DELIVERED", "CANCELLED", "FAILED"].includes(mission.status)
    )).length;
    if (!readyCount) return notify("Create and safety-check at least one assigned mission first.", "bad");
    queueFeedback({ title: "Starting delivery", detail: "The robot is following the validated route one safe cell at a time.", tone: "info", robotId: selectedMission?.assigned_robot_id || selectedRobotId || null });
    setAutoRunning(true);
    setPage("map");
    await stepAllMissions();
  }

  async function sendEvent(eventType, extra = {}) {
    if (!warehouseId) return notify("Create a warehouse first.", "bad");
    const cellEvents = ["OBSTACLE_ADDED", "OBSTACLE_REMOVED", "AISLE_BLOCKED", "AISLE_OPENED", "RESTRICTED_REGION_ADDED", "RESTRICTED_REGION_REMOVED"];
    if (cellEvents.includes(eventType) && !selectedCell) return notify("Click a cell on the map first.", "bad");
    try {
      const payload = { event_type: eventType, source: "operator-ui", ...extra };
      if (cellEvents.includes(eventType)) payload.location = selectedCell;
      const result = await request(`/warehouses/${warehouseId}/dynamic-events`, { method: "POST", body: JSON.stringify(payload) });
      await loadState(warehouseId, true);
      const robotId = extra.robot_id || selectedMission?.assigned_robot_id || selectedRobotId || null;
      const mapChange = ["OBSTACLE_ADDED", "OBSTACLE_REMOVED", "AISLE_BLOCKED", "AISLE_OPENED", "RESTRICTED_REGION_ADDED", "RESTRICTED_REGION_REMOVED"].includes(eventType);
      const title = eventType === "OBSTACLE_ADDED" || eventType === "AISLE_BLOCKED" ? "Obstacle found"
        : eventType === "RESTRICTED_REGION_ADDED" ? "Restricted area found"
          : eventType === "OBSTACLE_REMOVED" || eventType === "AISLE_OPENED" ? "Obstacle cleared"
            : eventType === "RESTRICTED_REGION_REMOVED" ? "Restricted area cleared"
              : eventType === "BATTERY_CHANGED" ? "Battery level updated"
                : eventType === "ROBOT_STATE_CHANGED" ? "Robot availability changed" : pretty(eventType);
      const detail = eventType === "OBSTACLE_ADDED" || eventType === "AISLE_BLOCKED" ? "A blocked cell was detected on the live warehouse map."
        : eventType === "RESTRICTED_REGION_ADDED" ? "A restricted cell was detected on the live warehouse map."
          : `Live warehouse state updated to version ${result.state_version}.`;
      if (mapChange) {
        queueFeedback({ title, detail, tone: eventType.includes("ADDED") || eventType.includes("BLOCKED") ? "warn" : "neutral", robotId, location: result.location || selectedCell });
        if (selectedMission?.current_plan_version_id || autoRunning) {
          queueFeedback({ title: "Waiting for next route check", detail: "Movement will pause briefly and compare alternatives only if this change blocks the path.", tone: "info", robotId, location: result.location || selectedCell, duration: 2600 });
        }
      } else {
        publishFeedback({ title, detail, tone: eventType.includes("ADDED") || eventType === "ROBOT_STATE_CHANGED" ? "warn" : "neutral", robotId, location: result.location || selectedCell });
      }
      notify(`${pretty(result.event_type)} applied. The warehouse is now at state ${result.state_version}.`, "good");
    } catch (error) { notify(`Change could not be applied: ${error.message}`, "bad"); }
  }

  async function randomEvent() {
    try {
      const result = await request("/simulation/random-event", { method: "POST", body: JSON.stringify({ warehouse_id: warehouseId, seed: Date.now() % 100000 }) });
      await loadState(warehouseId, true);
      const robotId = selectedMission?.assigned_robot_id || selectedRobotId || null;
      const mapChange = ["OBSTACLE_ADDED", "AISLE_BLOCKED", "RESTRICTED_REGION_ADDED"].includes(result.event_type);
      if (mapChange) {
        const restricted = result.event_type === "RESTRICTED_REGION_ADDED";
        queueFeedback({ title: restricted ? "Restricted area found" : "Obstacle found", detail: "The next movement step will check whether this blocks the current path.", tone: "warn", robotId, location: result.location || null });
      } else {
        publishFeedback({ title: "Warehouse event detected", detail: pretty(result.event_type), tone: "warn", robotId, location: result.location || null });
      }
      notify(`Automatic environment change: ${pretty(result.event_type)}.`, "warn");
    } catch (error) { notify(`Automatic change failed: ${error.message}`, "bad"); }
  }

  useEffect(() => {
    request("/health").then((health) => setPlannerMode(health.planner_mode || "test")).catch(() => {});
    loadWarehouses();
  }, []);
  useEffect(() => {
    if (!warehouseId) return undefined;
    const timer = window.setInterval(() => loadState(warehouseId, true), 5000);
    return () => window.clearInterval(timer);
  }, [warehouseId]);
  useEffect(() => { if (warehouseId && selectedMissionId) loadMissionDetails(selectedMissionId); }, [warehouseId, selectedMissionId, state.warehouse.state_version]);
  useEffect(() => {
    if (selectedPackage && !instructionEdited && !selectedMissionId) {
      setInstruction(buildInstruction(selectedPackage, priority));
    }
  }, [selectedPackage?.id, priority, instructionEdited, selectedMissionId]);
  useEffect(() => {
    if (!autoRunning || !warehouseId) return undefined;
    const timer = window.setInterval(async () => {
      if (automaticStepLock.current) return;
      automaticStepLock.current = true;
      await stepAllMissions();
      automaticStepLock.current = false;
    }, automaticStepMs);
    return () => window.clearInterval(timer);
  }, [autoRunning, warehouseId, missions, selectedMissionId, planVersionId, selectedRobotId, automaticStepMs]);
  useEffect(() => {
    if (!autoEvents || !warehouseId) return undefined;
    const timer = window.setInterval(randomEvent, Math.max(1, Number(autoEventSeconds)) * 1000);
    return () => window.clearInterval(timer);
  }, [autoEvents, autoEventSeconds, warehouseId]);

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas || !state.warehouse.width) return;
    canvas.width = Math.round(state.warehouse.width * cellSize);
    canvas.height = Math.round(state.warehouse.height * cellSize);
    const context = canvas.getContext("2d");
    const cells = new Map(state.cells.map((cell) => [`${cell.x}:${cell.y}`, cell]));
    const center = (location) => [location.x * cellSize + cellSize / 2, location.y * cellSize + cellSize / 2];
    const livePath = selectedRobot?.current_path?.length
      ? [selectedRobot.location, ...selectedRobot.current_path]
      : null;
    const route = livePath || pathData?.path || [];
    const routeCandidates = routeCandidatesForDisplay();
    const drawRoute = (points, color, width, dashed = false) => {
      if (!points || points.length < 2) return;
      context.save();
      context.strokeStyle = color;
      context.lineWidth = width;
      context.lineJoin = "round";
      context.lineCap = "round";
      context.setLineDash(dashed ? [8, 6] : []);
      context.beginPath();
      points.forEach((location, index) => { const [x, y] = center(location); if (index === 0) context.moveTo(x, y); else context.lineTo(x, y); });
      context.stroke();
      context.restore();
    };
    const drawRouteLabel = (candidate, color) => {
      if (!candidate?.path?.length) return;
      const point = candidate.path[Math.min(1, candidate.path.length - 1)];
      const [x, y] = center(point);
      context.save();
      context.fillStyle = color;
      context.font = `800 ${Math.max(10, cellSize * 0.18)}px system-ui`;
      context.textAlign = "center";
      context.textBaseline = "middle";
      context.fillText(candidate.label?.replace("Route ", "") || "R", x, y - cellSize * 0.28);
      context.restore();
    };
    context.fillStyle = "#f8fbfa";
    context.fillRect(0, 0, canvas.width, canvas.height);
    for (let y = 0; y < state.warehouse.height; y += 1) {
      for (let x = 0; x < state.warehouse.width; x += 1) {
        const cell = cells.get(`${x}:${y}`);
        const left = x * cellSize;
        const top = y * cellSize;
        let fill = "#ffffff";
        if (cell?.blocked || cell?.cell_type === "shelf") fill = "#26343b";
        if (cell?.restricted) fill = "#ffe0a6";
        if (cell?.cell_type === "pickup_station") fill = "#dceeff";
        if (cell?.cell_type === "delivery_station") fill = "#eadfff";
        if (cell?.cell_type === "charging_station") fill = "#cdf3e6";
        context.fillStyle = fill;
        context.fillRect(left + 1, top + 1, cellSize - 2, cellSize - 2);
        context.strokeStyle = "#d7e2df";
        context.lineWidth = 1;
        context.strokeRect(left, top, cellSize, cellSize);
        context.fillStyle = cell?.blocked || cell?.cell_type === "shelf" ? "#aebdb8" : "#8ba09a";
        context.font = `${Math.max(8, cellSize * 0.16)}px system-ui`;
        context.textAlign = "left";
        context.textBaseline = "top";
        context.fillText(`${x},${y}`, left + 4, top + 4);
        if (cell?.blocked || cell?.cell_type === "shelf") { context.fillStyle = "#ffffff"; context.font = `700 ${Math.max(10, cellSize * 0.24)}px system-ui`; context.textAlign = "center"; context.textBaseline = "middle"; context.fillText("S", left + cellSize / 2, top + cellSize / 2 + 4); }
        if (cell?.restricted) { context.fillStyle = "#9a5b12"; context.font = `700 ${Math.max(12, cellSize * 0.28)}px system-ui`; context.textAlign = "center"; context.textBaseline = "middle"; context.fillText("!", left + cellSize / 2, top + cellSize / 2 + 4); }
      }
    }
    state.robots.forEach((robot, index) => {
      if (robot.id === selectedRobotId || !robot.current_path?.length) return;
      drawRoute([robot.location, ...robot.current_path], ROBOT_COLORS[index % ROBOT_COLORS.length], Math.max(3, cellSize * 0.08));
    });
    routeCandidates.forEach((candidate, index) => {
      if (!candidate.path?.length || candidate.selected) return;
      const color = ["#2563a6", "#b45309", "#7c3aed"][index % 3];
      drawRoute(candidate.path, color, Math.max(3, cellSize * 0.08), true);
      drawRouteLabel(candidate, color);
    });
    drawRoute(route, "#6d28d9", Math.max(4, cellSize * 0.13));
    drawRoute(recoveryRoutePreview?.original_route, "#c2410c", Math.max(3, cellSize * 0.09), true);
    routeCandidates.forEach((candidate) => {
      if (!candidate.path?.length || !candidate.selected) return;
      drawRoute(candidate.path, "#0f766e", Math.max(4, cellSize * 0.12));
      drawRouteLabel(candidate, "#0f766e");
    });
    drawRoute(recoveryRoutePreview?.new_route, "#0f766e", Math.max(4, cellSize * 0.12));
    if (liveFeedback?.location) {
      context.strokeStyle = liveFeedback.tone === "warn" || liveFeedback.tone === "bad" ? "#c2410c" : "#0f766e";
      context.lineWidth = 4;
      context.strokeRect(liveFeedback.location.x * cellSize + 3, liveFeedback.location.y * cellSize + 3, cellSize - 6, cellSize - 6);
    }
    if (selectedCell) { context.strokeStyle = "#111827"; context.lineWidth = 4; context.strokeRect(selectedCell.x * cellSize + 3, selectedCell.y * cellSize + 3, cellSize - 6, cellSize - 6); }
    state.charging_stations.forEach((station, index) => { const [x, y] = center(station.location); context.fillStyle = station.status === "AVAILABLE" ? "#0f766e" : "#b42318"; context.font = `700 ${Math.max(10, cellSize * 0.19)}px system-ui`; context.textAlign = "center"; context.textBaseline = "middle"; context.fillText(`C${index + 1}`, x, y + 4); });
    state.packages.forEach((item, index) => { const [x, y] = center(item.pickup_location); context.fillStyle = item.status === "DELIVERED" ? "#8c9b96" : "#b45309"; context.font = `700 ${Math.max(9, cellSize * 0.17)}px system-ui`; context.textAlign = "center"; context.textBaseline = "middle"; context.fillText(`P${index + 1}`, x, y + 4); });
    state.robots.forEach((robot, index) => {
      const [x, y] = center(robot.location);
      const color = ROBOT_COLORS[index % ROBOT_COLORS.length];
      context.save();
      context.fillStyle = color;
      context.beginPath();
      context.roundRect(x - cellSize * 0.32, y - cellSize * 0.26, cellSize * 0.64, cellSize * 0.52, 8);
      context.fill();
      if (robot.id === selectedRobotId) { context.strokeStyle = "#111827"; context.lineWidth = 3; context.stroke(); }
      context.fillStyle = "#ffffff";
      context.font = `700 ${Math.max(10, cellSize * 0.22)}px system-ui`;
      context.textAlign = "center";
      context.textBaseline = "middle";
      context.fillText(`R${index + 1}`, x, y + 3);
      context.restore();
      if (liveFeedback?.robotId === robot.id) {
        const title = liveFeedback.title.slice(0, 30);
        const detail = liveFeedback.detail.slice(0, 38);
        const width = Math.min(Math.max(cellSize * 2.5, context.measureText(detail).width + 18), Math.max(150, canvas.width - 8));
        const left = Math.max(4, Math.min(canvas.width - width - 4, x - width / 2));
        const top = Math.max(4, y - cellSize * 0.5 - 56);
        const color = liveFeedback.tone === "warn" || liveFeedback.tone === "bad" ? "#c2410c" : liveFeedback.tone === "good" ? "#0f766e" : "#2563a6";
        context.save();
        context.fillStyle = "rgba(255, 255, 255, 0.96)";
        context.strokeStyle = color;
        context.lineWidth = 2;
        context.beginPath();
        context.roundRect(left, top, width, 48, 7);
        context.fill();
        context.stroke();
        context.fillStyle = color;
        context.font = `700 ${Math.max(10, cellSize * 0.18)}px system-ui`;
        context.textAlign = "left";
        context.textBaseline = "top";
        context.fillText(title, left + 9, top + 7, width - 18);
        context.fillStyle = "#40514a";
        context.font = `${Math.max(9, cellSize * 0.15)}px system-ui`;
        context.fillText(detail, left + 9, top + 27, width - 18);
        context.restore();
      }
    });
  }, [cellSize, liveFeedback, pathData, recoveryRoutePreview, selectedCell, selectedRobot, selectedRobotId, state]);

  function canvasLocation(event) {
    const rect = canvasRef.current.getBoundingClientRect();
    return { x: Math.max(0, Math.min(state.warehouse.width - 1, Math.floor(((event.clientX - rect.left) / rect.width) * state.warehouse.width))), y: Math.max(0, Math.min(state.warehouse.height - 1, Math.floor(((event.clientY - rect.top) / rect.height) * state.warehouse.height))) };
  }

  function currentExplanation() {
    if (!warehouseId) return "Create the demo warehouse to load robots, packages, shelves, and charging points.";
    if (autoRunning) return "The robot is moving automatically. The backend checks the next cell before every move.";
    if (selectedMission?.execution_state === "PAUSED") return "The robot is paused because the current route is no longer safe. Create a fresh safe plan after checking the map.";
    if (selectedMission?.status === "DELIVERED") return "Delivery confirmed by the simulator. The package was dropped off at the destination.";
    if (validation?.status === "VALID") return "The route passed safety, battery, priority, and collision checks. Start delivery when ready.";
    return notice.text;
  }

  function renderMap() {
    const routeCandidates = routeCandidatesForDisplay();
    return <section className="panel map-card"><div className="panel-heading"><div><span className="eyebrow">Live map</span><h2>{state.warehouse.name || "Warehouse map"}</h2></div><div className="map-version">State {state.warehouse.state_version || 0}</div></div><div className="map-help">Click a tile to select it for a live change. Small numbers are coordinates; short labels identify live robots, packages, and charging points. The solid purple line is the current route.</div>{state.warehouse.width ? <div className="map-frame"><canvas ref={canvasRef} onClick={(event) => setSelectedCell(canvasLocation(event))} /></div> : <Empty title="Map is waiting" detail="Create a warehouse first." />}<div className="map-legend"><span><i className="legend robot" />R1 robot</span><span><i className="legend package" />P1 package</span><span><i className="legend shelf" />Shelf or obstacle</span><span><i className="legend route" />Current route</span><span><i className="legend candidate" />Route A/B</span><span><i className="legend old-route" />Old route</span><span><i className="legend new-route" />Best route</span><span><i className="legend restricted" />Restricted</span><span><i className="legend station" />C1 charging</span></div>{routeCandidates.length > 0 && <p className="route-note"><i className="legend candidate" /> Dotted blue/orange paths are candidate routes. <i className="legend new-route" /> Solid teal is the selected energy-efficient route.</p>}<label className="zoom-row">Map size <input type="range" min="0.7" max="1.55" step="0.05" value={zoom} onChange={(event) => setZoom(Number(event.target.value))} /></label></section>;
  }

  function renderMovementControls() {
    const activeCount = hasValidSelectedPlan()
      ? missions.filter((mission) => mission.assigned_robot_id && mission.current_plan_version_id && !["DELIVERED", "CANCELLED", "FAILED"].includes(mission.status)).length
      : 0;
    return <section className="panel movement-card"><div className="panel-heading"><div><span className="eyebrow">Automatic movement</span><h2>Run all ready robots</h2></div><Badge>{autoRunning ? "MOVING" : selectedMission?.execution_state || "WAITING"}</Badge></div><p className="plain-help">One cell every {automaticStepMs / 1000} seconds. {activeCount} assigned mission(s) move together in each backend tick; blocked robots pause independently.</p><div className="movement-buttons"><button className="primary big-button" type="button" onClick={startAutomaticMovement} disabled={!activeCount || autoRunning}>Start delivery</button><button className="big-button" type="button" onClick={() => setAutoRunning(false)} disabled={!autoRunning}>Pause delivery</button></div></section>;
  }

  function renderPlannerInterpretation() {
    const intent = planResult?.extracted_intent;
    if (!intent && !planResult?.clarification_questions?.length && !planResult?.contradictions?.length) return null;
    return <section className="panel interpretation-card"><div className="panel-heading"><div><span className="eyebrow">Natural-language understanding</span><h2>What the planner understood</h2></div><Badge>{planResult.status}</Badge></div>{intent && <div className="interpretation-grid"><span>Package<strong>{intent.package_reference || intent.package_id || "Not identified"}</strong></span><span>Destination<strong>{formatLocation(intent.destination)}</strong></span><span>Robot<strong>{intent.robot_id || selectedRobot?.name || "Assigned after planning"}</strong></span><span>Priority<strong>{intent.priority == null ? "Normal" : intent.priority}</strong></span></div>}{planResult.clarification_questions?.map((question) => <p className="plain-help" key={question}>Question: {question}</p>)}{planResult.contradictions?.map((contradiction) => <p className="interpretation-error" key={contradiction}>Cannot plan: {contradiction}</p>)}</section>;
  }

  function renderPackageCreator() {
    const fields = [["reference", "Package reference", "text", "Example: PKG-NEW-01"], ["pickup_x", "Pickup X", "number", "0 to map width - 1"], ["pickup_y", "Pickup Y", "number", "0 to map height - 1"]];
    return <details className="panel package-creator"><summary>Add a new package</summary><p className="plain-help">Enter where the package is stored. Choose its delivery destination later in the mission sentence.</p><div className="package-form-grid">{fields.map(([field, label, type, placeholder]) => <label key={field}>{label}<input type={type} value={packageForm[field]} onChange={(event) => updatePackageField(field, event.target.value)} placeholder={placeholder} /></label>)}</div><button type="button" className="primary" onClick={createPackage} disabled={busy}>Add package to warehouse</button></details>;
  }

  function renderMissionForm() {
    const actions = planResult?.plan?.actions || [];
    return <section className="panel mission-card"><div className="panel-heading"><div><span className="eyebrow">Give the job</span><h2>Mission setup</h2></div><button type="button" onClick={startNewMission}>New mission</button></div><div className="form-grid"><label>Package<select value={selectedPackageId} onChange={(event) => choosePackage(event.target.value)}><option value="">Choose a package</option>{state.packages.map((item) => <option key={item.id} value={item.id}>{item.reference} - {pretty(item.status)}</option>)}</select>{selectedPackage && <small>Pickup location {formatLocation(selectedPackage.pickup_location)}. Destination comes from your instruction.</small>}</label><label>Robot<select disabled={priority === "urgent"} value={selectedRobotId} onChange={(event) => setSelectedRobotId(event.target.value)}><option value="">{priority === "urgent" ? "Automatic: highest battery" : "Choose a robot"}</option>{state.robots.map((robot) => <option key={robot.id} value={robot.id}>{robot.name} - {Math.round(robot.battery_level)}% battery</option>)}</select>{priority === "urgent" && <small>Urgent work is assigned to the available robot with the highest battery.</small>}</label><label>Priority<select value={priority} onChange={(event) => choosePriority(event.target.value)}><option value="normal">Normal delivery</option><option value="urgent">Urgent delivery</option></select></label></div><label className="instruction-label">Instruction to the planner<textarea value={instruction} onChange={(event) => { setInstruction(event.target.value); setInstructionEdited(true); }} rows="2" placeholder="Example: please deliver it to my friend at (4, 5)" /></label><div className="action-buttons"><button className="primary" type="button" onClick={planMission} disabled={busy || !selectedPackageId}>{planningInProgress ? "Creating safe plan..." : "Create safe plan"}</button></div>{planResult?.status && <div className="result-strip"><span>Plan status</span><Badge>{planResult.status}</Badge>{planVersionId && <small>Saved plan: {planVersionId.slice(0, 8)}</small>}</div>}{actions.length > 0 && <div className="result-section"><h3>Robot plan</h3>{actions.map((action, index) => <div className="action-line" key={`${action.action_type}-${index}`}><b>{index + 1}</b><strong>{pretty(action.action_type)}</strong><span>{formatLocation(action.location)}</span></div>)}</div>}{validation && <div className={`validation ${statusTone(validation.status)}`}><Badge>{validation.status}</Badge><strong>{validation.status === "VALID" ? "Safe to start" : "Robot must stay stopped"}</strong><span>{validation.violations?.length || 0} problem(s)</span>{validation.violations?.map((item, index) => <p key={`${item.constraint_type}-${index}`}>{constraintExplanation(item)}</p>)}</div>}</section>;
  }

  function renderEnvironmentControls() {
    return <section className="panel environment-card"><div className="panel-heading"><div><span className="eyebrow">Change the warehouse</span><h2>Obstacles and live changes</h2></div><span className="selected-cell">{selectedCell ? `Cell ${formatLocation(selectedCell)}` : "Click a cell on the map"}</span></div><p className="plain-help">Select a cell on the map, then change it. The map and route update immediately.</p><div className="environment-buttons"><button type="button" onClick={() => sendEvent("OBSTACLE_ADDED")}>Block this cell</button><button type="button" onClick={() => sendEvent("OBSTACLE_REMOVED")}>Clear this cell</button><button type="button" onClick={() => sendEvent("RESTRICTED_REGION_ADDED")}>Mark restricted</button><button type="button" onClick={() => sendEvent("RESTRICTED_REGION_REMOVED")}>Remove restriction</button></div><div className="secondary-controls"><label>Charging point<select value={selectedStationId} onChange={(event) => setSelectedStationId(event.target.value)}>{state.charging_stations.map((station) => <option key={station.id} value={station.id}>{station.name} - {pretty(station.status)}</option>)}</select></label><button type="button" onClick={() => sendEvent("CHARGING_STATION_CHANGED", { charging_station_id: selectedStation?.id, details: { status: "DISABLED", available_slots: 0 } })} disabled={!selectedStation}>Disable charging point</button><button type="button" onClick={() => sendEvent("CHARGING_STATION_CHANGED", { charging_station_id: selectedStation?.id, details: { status: "AVAILABLE", available_slots: selectedStation?.capacity || 1 } })} disabled={!selectedStation}>Enable charging point</button></div><div className="secondary-controls"><label>Robot to change<select value={selectedRobotId} onChange={(event) => setSelectedRobotId(event.target.value)}>{state.robots.map((robot, index) => <option key={robot.id} value={robot.id}>R{index + 1} - {pretty(robot.status)}</option>)}</select></label><label>Set battery %<input type="number" min="0" max="100" value={batteryOverride} onChange={(event) => setBatteryOverride(event.target.value)} placeholder="15" /></label><button type="button" onClick={() => sendEvent("BATTERY_CHANGED", { robot_id: selectedRobotId, details: { battery_level: Number(batteryOverride) } })} disabled={!selectedRobotId || batteryOverride === ""}>Apply battery</button><button type="button" onClick={() => sendEvent("ROBOT_STATE_CHANGED", { robot_id: selectedRobotId, details: { status: "FAULT" } })} disabled={!selectedRobotId}>Make robot unavailable</button><button type="button" onClick={() => sendEvent("ROBOT_STATE_CHANGED", { robot_id: selectedRobotId, details: { status: "AVAILABLE" } })} disabled={!selectedRobotId}>Make robot available</button></div><details className="advanced-events"><summary>Advanced random event test</summary><p className="plain-help">Optional: let the simulator inject procedural changes for research testing.</p><div className="automatic-changes"><label><input type="checkbox" checked={autoEvents} onChange={(event) => setAutoEvents(event.target.checked)} /> Run random events automatically</label><label>Every <input type="number" min="5" value={autoEventSeconds} onChange={(event) => setAutoEventSeconds(Number(event.target.value))} /> seconds</label><button type="button" onClick={randomEvent}>Make one random change</button></div></details></section>;
  }

  function renderRobotsAndPackages() {
    return <section className="data-grid"><div className="panel list-card"><div className="panel-heading"><div><span className="eyebrow">Robots</span><h2>Robot status</h2></div><span className="muted">{state.robots.length} total</span></div>{state.robots.length ? state.robots.map((robot, index) => <div className="robot-row" key={robot.id}><span className="robot-symbol" style={{ background: ROBOT_COLORS[index % ROBOT_COLORS.length] }}>R{index + 1}</span><div className="row-main"><strong>{robot.name}</strong><span>R{index + 1} | Location {formatLocation(robot.location)} | {pretty(robot.status)} | Load {robot.current_load}/{robot.carrying_capacity}</span></div><div className="battery"><i style={{ width: `${robot.battery_level}%` }} /><span>{Math.round(robot.battery_level)}%</span></div></div>) : <Empty title="No robots" detail="Create a warehouse first." />}</div><div className="panel list-card"><div className="panel-heading"><div><span className="eyebrow">Packages</span><h2>Package status</h2></div><span className="muted">{state.packages.length} total</span></div>{state.packages.length ? state.packages.map((item, index) => <div className="package-row" key={item.id}><span className="package-symbol">P{index + 1}</span><div className="row-main"><strong>{item.reference}</strong><span>P{index + 1} | Pickup {formatLocation(item.pickup_location)}</span></div><Badge>{item.status}</Badge></div>) : <Empty title="No packages" detail="Create a warehouse first." />}</div></section>;
  }

  function renderActivity() {
    const items = [...uiEvents, ...(history.dynamic_events || []).map((event) => ({ time: event.created_at, title: pretty(event.event_type), detail: `Warehouse state ${event.state_version}`, tone: "warn" })), ...(history.execution_events || []).map((event) => ({ time: event.event_at, title: pretty(event.event_type), detail: "Simulator confirmation", tone: "good" })), ...(recoveryEvents || []).map((event) => ({ time: event.created_at, title: pretty(event.recovery_strategy), detail: pretty(event.final_outcome), tone: "good" }))].sort((a, b) => new Date(b.time) - new Date(a.time)).slice(0, 12);
    return <section className="panel activity-card"><div className="panel-heading"><div><span className="eyebrow">What just happened</span><h2>Activity</h2></div><span className="muted">updates automatically</span></div>{items.length ? <div className="activity-list">{items.map((item, index) => <div className="activity-row" key={`${item.time}-${index}`}><i className={`activity-dot ${item.tone}`} /><div><strong>{item.title}</strong><span>{item.detail}</span></div><time>{formatTime(item.time)}</time></div>)}</div> : <Empty title="Nothing has happened yet" detail="Planning, movement, and environment changes will appear here." />}</section>;
  }

  function renderSetupForm() {
    const fields = [
      ["name", "Warehouse name", "text"],
      ["width", "Width", "number"],
      ["height", "Height", "number"],
      ["robot_count", "Robot count", "number"],
      ["package_count", "Package count", "number"],
      ["charging_station_count", "Charging station count", "number"],
    ];
    const deleteTarget = warehouses.find((warehouse) => warehouse.id === deleteCandidateId);
    return <section className="setup-layout"><div className="panel setup-card"><span className="eyebrow">Start here</span><h2>Create your warehouse</h2><p>Enter the warehouse details. Layout and charging settings use the project defaults.</p>{warehouses.length > 0 && <div className="existing-warehouse"><label>Saved warehouse<select value={selectedWarehouseId} onChange={(event) => { setSelectedWarehouseId(event.target.value); setDeleteCandidateId(""); }}><option value="">Choose a saved warehouse</option>{warehouses.map((warehouse) => <option key={warehouse.id} value={warehouse.id}>{warehouse.name} - state {warehouse.state_version}</option>)}</select></label><div className="saved-warehouse-actions"><button type="button" onClick={() => switchWarehouse(selectedWarehouseId)} disabled={!selectedWarehouseId || busy}>Open warehouse</button><button className="danger" type="button" onClick={() => requestDeleteWarehouse(selectedWarehouseId)} disabled={!selectedWarehouseId || busy}>Delete warehouse</button></div>{deleteTarget && <div className="delete-confirmation"><span>Delete "{deleteTarget.name}" and its saved mission data?</span><div><button className="danger" type="button" onClick={() => deleteWarehouse(deleteTarget.id)} disabled={busy}>Confirm delete</button><button type="button" onClick={() => setDeleteCandidateId("")} disabled={busy}>Cancel</button></div></div>}</div>}<div className="setup-grid">{fields.map(([field, label, type]) => <label key={field}>{label}<input type={type} step={["width", "height", "robot_count", "package_count", "charging_station_count"].includes(field) ? "1" : "any"} value={warehouseForm[field]} onChange={(event) => updateWarehouseField(field, event.target.value)} placeholder="Enter a value" /></label>)}</div><small>Package count may be 0.</small><button className="primary big-button" type="button" onClick={createWarehouse} disabled={busy}>Create warehouse</button></div></section>;
  }

  function renderMissionWorkspace() {
    return <div className="workspace-grid"><div className="workspace-left">{renderMissionForm()}</div><div className="workspace-right">{renderPlannerInterpretation()}{renderMovementControls()}</div></div>;
  }

  function renderWarehouseWorkspace() {
    return <><div className="workspace-grid warehouse-workspace"><div className="workspace-left">{renderEnvironmentControls()}</div><div className="workspace-right">{renderMap()}</div></div>{renderPackageCreator()}</>;
  }

  function renderLiveWorkspace() {
    const pages = [["mission", "Mission"], ["map", "Live map"], ["fleet", "Fleet"], ["activity", "Activity"]];
    const deleteTarget = warehouses.find((warehouse) => warehouse.id === deleteCandidateId);
    return <>
      <div className="workspace-heading">
        <div>
          <span className="eyebrow">Live warehouse</span>
          <h2>{state.warehouse.name}</h2>
          <p>Live SQLite state | Charge target {Math.round(state.warehouse.charge_target_percent || 100)}%</p>
        </div>
        <div className="warehouse-switcher">
          <label>Switch warehouse<select value={warehouseId} onChange={(event) => switchWarehouse(event.target.value)}>{warehouses.map((warehouse) => <option key={warehouse.id} value={warehouse.id}>{warehouse.name} - state {warehouse.state_version}</option>)}</select></label>
          <div className="workspace-actions"><button type="button" onClick={resetWarehouse} disabled={busy}>Reset simulation</button><button type="button" onClick={startWarehouseSetup}>New warehouse</button><button className="danger" type="button" onClick={() => requestDeleteWarehouse(warehouseId)} disabled={busy}>Delete warehouse</button></div>
          {deleteTarget && deleteTarget.id === warehouseId && <div className="delete-confirmation"><span>Delete "{deleteTarget.name}" and its saved mission data?</span><div><button className="danger" type="button" onClick={() => deleteWarehouse(deleteTarget.id)} disabled={busy}>Confirm delete</button><button type="button" onClick={() => setDeleteCandidateId("")} disabled={busy}>Cancel</button></div></div>}
        </div>
      </div>
      <nav className="workflow-nav" aria-label="Warehouse workflow">{pages.map(([key, label], index) => <React.Fragment key={key}><button className={page === key ? "active" : ""} type="button" onClick={() => setPage(key)} aria-current={page === key ? "step" : undefined}>{index + 1}. {label}</button>{index < pages.length - 1 && <span aria-hidden="true">&rarr;</span>}</React.Fragment>)}</nav>
      {page === "mission" && <>{renderMissionWorkspace()}</>}
      {page === "map" && <><div className="workspace-grid warehouse-workspace"><div className="workspace-left">{renderMap()}</div><div className="workspace-right">{renderEnvironmentControls()}</div></div><div className="page-actions"><button type="button" onClick={() => setPage("mission")}>Back to mission</button><button className="primary" type="button" onClick={() => setPage("fleet")}>Continue to fleet</button></div></>}
      {page === "fleet" && <>{renderRobotsAndPackages()}{renderPackageCreator()}<div className="page-actions"><button type="button" onClick={() => setPage("map")}>Back to live map</button><button className="primary" type="button" onClick={() => setPage("activity")}>View activity</button></div></>}
      {page === "activity" && <>{renderActivity()}<div className="page-actions"><button type="button" onClick={() => setPage("fleet")}>Back to fleet</button><button className="primary" type="button" onClick={() => setPage("mission")}>Return to mission</button></div></>}
    </>;
  }

  return <main className="app-shell"><header className="topbar"><div className="brand"><div className="brand-mark">WH</div><div><span className="eyebrow">Autonomous warehouse</span><h1>Mission Center</h1><p>Plan, watch, and safely recover warehouse deliveries.</p></div></div><div className="top-actions"><span className={`connection ${warehouseId ? "online" : "waiting"}`}><i />{warehouseId ? "Backend connected" : "Waiting for setup"}</span>{warehouseId && <button className="primary" type="button" onClick={startWarehouseSetup}>New warehouse</button>}</div></header><div className="context-bar"><span>{state.warehouse.name || "No warehouse created"}</span><span>{warehouseId ? `Live state ${state.warehouse.state_version}` : "Enter setup values to begin"}</span><span>{warehouseId ? `${missions.filter((mission) => !["DELIVERED", "CANCELLED"].includes(mission.status)).length} active mission(s)` : ""}</span></div>{notice.text && <div className={`toast ${notice.kind}`} role="status">{notice.text}</div>}{liveFeedback && <aside className={`live-feedback ${liveFeedback.tone}`} role="status"><strong>{liveFeedback.title}</strong><span>{liveFeedback.detail}</span></aside>}<section className="screen-content">{warehouseId ? renderLiveWorkspace() : renderSetupForm()}</section><footer><span>Live data from FastAPI and SQLite</span><span>State changes are simulator-confirmed</span></footer></main>;
}

export default App;

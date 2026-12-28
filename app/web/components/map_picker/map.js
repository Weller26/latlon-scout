function getLeaflet() {
    if (window.L) {
        return Promise.resolve(window.L);
    }
    return Promise.reject(new Error("Bundled Leaflet library is unavailable."));
}

function buildPopupElement(title, lines) {
    const wrapper = document.createElement("div");
    const heading = document.createElement("strong");
    heading.textContent = title;
    wrapper.appendChild(heading);

    for (const line of lines) {
        if (!line) continue;
        wrapper.appendChild(document.createElement("br"));
        const span = document.createElement("span");
        span.textContent = line;
        wrapper.appendChild(span);
    }
    return wrapper;
}

function shouldIgnoreMapClick(state, event) {
    if (state.isDragging || state.pointerMoved) {
        return true;
    }
    if (state.lastDragEndAt > 0 && performance.now() - state.lastDragEndAt < 300) {
        return true;
    }
    const origEvent = event.originalEvent;
    if (origEvent) {
        if (typeof origEvent.button === "number" && origEvent.button !== 0) {
            return true;
        }
        const target = origEvent.target;
        if (
            target &&
            typeof target.closest === "function" &&
            target.closest(".leaflet-control, .leaflet-popup")
        ) {
            return true;
        }
        if (
            state.pointerDownPos &&
            typeof origEvent.clientX === "number" &&
            typeof origEvent.clientY === "number" &&
            Math.hypot(
                origEvent.clientX - state.pointerDownPos.x,
                origEvent.clientY - state.pointerDownPos.y
            ) > 5
        ) {
            return true;
        }
    }
    return false;
}

function vehicleDetails(vehicle) {
    const confirmed = vehicle.directionConfirmed;
    let heading = "Направление определить не удалось";
    if (vehicle.heading && Number.isFinite(vehicle.bearing)) {
        const symbol = "↑↗→↘↓↙←↖"[Math.round(vehicle.bearing / 45) % 8];
        const prefix = vehicle.bearingSource === "history"
            ? "Последнее известное направление"
            : vehicle.bearingConfirmed ? "Направление движения" : "Предположительно";
        heading = `${prefix}: ${vehicle.heading} ${symbol}`;
    }
    return [
        vehicle.board && `Борт №${vehicle.board}`,
        Number.isFinite(vehicle.speed) && `Скорость: ${vehicle.speed} км/ч`,
        Number.isFinite(vehicle.speed) && `Состояние: ${vehicle.speed > 0 ? "движется" : "стоит"}`,
        heading,
        vehicle.direction && `${confirmed ? "Следует" : "Предположительно"}: ${vehicle.direction}`,
        vehicle.nextStop && `Следующая остановка${confirmed ? "" : " (вероятно)"}: ${vehicle.nextStop}`,
        `Время GPS-отметки: ${vehicle.time}`,
        "Источник: ЕТТУ",
    ];
}

const vehicleNames = { tram: "Трамвай", trolleybus: "Троллейбус", bus: "Автобус" };

function vehicleIcon(vehicle) {
    const content = document.createElement("span");
    content.className = "latlon-vehicle-body";
    if (Number.isFinite(vehicle.bearing)) {
        content.classList.add("oriented");
        const ns = "http://www.w3.org/2000/svg";
        const shape = document.createElementNS(ns, "svg");
        shape.setAttribute("viewBox", "-27 -27 54 54");
        shape.setAttribute("aria-hidden", "true");
        shape.style.transform = `rotate(${vehicle.bearing}deg)`;
        const outline = document.createElementNS(ns, "path");
        // A pointed nose and a notched tail distinguish opposite headings.
        outline.setAttribute("d", "M0 -25 L16 -5 L18 17 L0 13 L-18 17 L-16 -5 Z");
        if (!vehicle.bearingConfirmed) outline.setAttribute("stroke-dasharray", "4 3");
        shape.appendChild(outline);
        content.appendChild(shape);
    }
    const number = document.createElement("span");
    number.className = "latlon-route-number";
    number.textContent = vehicle.route;
    if (vehicle.route.length > 2) content.classList.add("long-route");
    content.appendChild(number);
    return content;
}

function updateVehicleSize(map) {
    const size = Math.max(30, Math.min(42, 36 + (map.getZoom() - 15) * 3));
    map.getContainer().style.setProperty("--vehicle-size", `${size}px`);
}

function updateVehicles(L, state, vehicles) {
    const key = JSON.stringify(vehicles);
    if (state.vehicleKey === key) return;

    state.vehicleLayer.clearLayers();
    for (const vehicle of vehicles) {
        const title = `${vehicleNames[vehicle.mode]} №${vehicle.route}`;
        const icon = L.divIcon({
            className: `latlon-vehicle latlon-${vehicle.mode}`,
            html: vehicleIcon(vehicle),
            iconSize: [32, 32],
        });
        L.marker([vehicle.lat, vehicle.lon], { icon, title, riseOnHover: true })
            .addTo(state.vehicleLayer)
            .bindPopup(buildPopupElement(title, vehicleDetails(vehicle)));
    }
    state.vehicleKey = key;
}

function updateNetwork(L, state, networks) {
    const key = JSON.stringify(networks);
    if (key === state.networkKey) return;
    state.networkLayer.clearLayers();
    const colors = { tram: "#7736ba", trolleybus: "#0369a1", bus: "#047857" };
    const options = { renderer: state.networkRenderer, bubblingMouseEvents: false };

    for (const { mode, lines } of networks) {
        for (const [number, segments] of Object.entries(lines)) {
            const title = `${vehicleNames[mode]} №${number}`;
            L.polyline(segments, {
                ...options, color: colors[mode], weight: 5, opacity: 0.7,
            }).addTo(state.networkLayer).bindPopup(buildPopupElement(title, []));
        }
    }
    for (const { mode, stops } of networks) {
        for (const stop of stops) {
            L.circleMarker(stop.position, {
                ...options, color: colors[mode], radius: 4, weight: 2,
                fillColor: "#fff", fillOpacity: 1,
            }).addTo(state.networkLayer).bindPopup(
                () => buildPopupElement(stop.name || "Остановка", [
                    stop.direction,
                    [vehicleNames[mode], stop.routes.join(", ")].filter(Boolean).join(" · "),
                    mode === "bus" && "Остановка · OpenStreetMap",
                ])
            );
        }
    }
    state.networkKey = key;
}

const routeColors = ["#1d4ed8", "#9333ea", "#0f766e", "#be185d", "#b45309", "#475569"];
const routeModes = {
    walking: "Пешком", driving: "Авто", cycling: "Велосипед", public_transit: "Транспорт",
};

function drawRoutes(L, state, routes, bounds) {
    const legend = state.map.getContainer().parentElement.querySelector("[data-routes]");
    legend.replaceChildren();
    const endpoints = new Map();
    const groups = [];
    routes.forEach((route, index) => {
        const path = route.geometry;
        const start = route.origin || path[0];
        const dest = [route.lat, route.lon];
        const color = routeColors[index % routeColors.length];
        const mode = routeModes[route.mode] || route.mode;
        const label = `${index + 1}. ${mode} · ${route.duration} · ${route.distance}`;
        const gaps = new Set(route.schematicEdges);
        const details = [label, route.summary];
        if (!path.length) details.push("Нет данных о линии маршрута");
        if (gaps.size) details.push("Пунктир — примерный участок");
        for (const [pos, title, name] of [
            [start, "Начало маршрута", route.originName],
            [dest, "Цель маршрута", route.name],
        ]) {
            if (!pos) continue;
            bounds.extend(pos);
            const key = pos.join(",");
            if (!endpoints.has(key)) {
                endpoints.set(key, {
                    pos, title, name, start: pos === start,
                    lines: [pos.map(n => n.toFixed(6)).join(", ")],
                });
            }
            const endpoint = endpoints.get(key);
            if (pos === start && route.name) endpoint.lines.push(`До: ${route.name}`);
            endpoint.lines.push(...details);
        }

        const group = L.layerGroup().addTo(state.overlayLayer);
        groups.push(group);
        const sections = [[], []];
        for (let i = 1; i < path.length; i++) {
            const schematic = gaps.has(i - 1);
            const parts = sections[Number(schematic)];
            if (i === 1 || schematic !== gaps.has(i - 2)) parts.push([path[i - 1]]);
            parts.at(-1).push(path[i]);
        }
        sections.forEach((parts, schematic) => {
            if (!parts.length) return;
            // Keep the outer colors visible where itineraries share a road.
            const width = 4 + Math.min(3, routes.length - index - 1) * 3;
            const options = {
                pane: "routes", color, weight: schematic ? 3 : width,
                dashArray: schematic ? "4 7" : null,
                bubblingMouseEvents: false, smoothFactor: 0.5,
            };
            L.polyline(parts, { ...options, color: "#fff", weight: options.weight + 1,
                interactive: false }).addTo(group);
            const line = L.polyline(parts, options).addTo(group)
                .bindPopup(buildPopupElement(label, details.slice(1)));
            bounds.extend(line.getBounds());
        });
        const row = document.createElement("label");
        const toggle = document.createElement("input");
        toggle.type = "checkbox";
        toggle.checked = true;
        toggle.disabled = !path.length;
        toggle.style.accentColor = color;
        toggle.addEventListener("change", () => {
            if (toggle.checked) {
                group.addTo(state.overlayLayer);
                for (const higher of groups.slice(index + 1)) {
                    if (state.overlayLayer.hasLayer(higher)) {
                        higher.eachLayer(line => line.bringToFront());
                    }
                }
            } else {
                state.overlayLayer.removeLayer(group);
            }
        });
        row.append(toggle, document.createTextNode(details.join(" · ")));
        legend.appendChild(row);
    });
    state.originMarker.bringToFront();
    for (const endpoint of endpoints.values()) {
        L.circleMarker(endpoint.pos, {
            radius: endpoint.start ? 6 : 8, color: "#fff", weight: 1.5,
            fillColor: endpoint.start ? "#ea580c" : "#059669",
            fillOpacity: 1, bubblingMouseEvents: false,
        }).addTo(state.overlayLayer).bindPopup(buildPopupElement(
            endpoint.name || endpoint.title, endpoint.lines
        ));
    }
}

function updateMapContent(L, state, data) {
    updateNetwork(L, state, data.networks || []);
    state.map.getContainer().classList.toggle("latlon-directions", data.showDirection !== false);
    updateVehicles(L, state, data.vehicles || []);
    const origin = [data.origin.lat, data.origin.lon];
    const originKey = `${origin[0].toFixed(6)},${origin[1].toFixed(6)}`;
    const overlayKey = JSON.stringify({
        places: data.places || [],
        routes: data.routes || [],
    });

    state.originMarker.setLatLng(origin);
    state.originMarker.setPopupContent(
        buildPopupElement("Выбранная точка", [
            `${origin[0].toFixed(6)}, ${origin[1].toFixed(6)}`,
            "Короткий клик — выбрать точку, зажатие ЛКМ — двигать карту.",
        ])
    );

    if (state.lastOverlayKey !== overlayKey) {
        state.overlayLayer.clearLayers();
        const routes = data.routes || [];
        const bounds = L.latLngBounds(routes.length ? [] : [origin]);

        for (const place of data.places || []) {
            const pos = [place.lat, place.lon];
            if (!routes.length) bounds.extend(pos);
            const lines = [];
            if (place.address) lines.push(place.address);
            if (typeof place.distance_m === "number") {
                lines.push(`~${place.distance_m} м по прямой`);
            }
            if (place.source) lines.push(`Источник: ${place.source}`);

            L.circleMarker(pos, {
                radius: 7,
                color: "#ffffff",
                weight: 1.5,
                fillColor: "#dc2626",
                fillOpacity: 0.95,
            })
                .addTo(state.overlayLayer)
                .bindPopup(buildPopupElement(place.name || "Место", lines));
        }

        drawRoutes(L, state, routes, bounds);

        if (
            bounds.isValid() &&
            bounds.getNorthEast().distanceTo(bounds.getSouthWest()) > 5
        ) {
            state.map.fitBounds(bounds.pad(0.2), { maxZoom: 16 });
        } else if (state.lastOverlayKey && !routes.length && !data.places?.length) {
            state.map.panTo(origin);
        }
        state.lastOverlayKey = overlayKey;
    } else if (state.lastOriginKey !== originKey && state.lastPickedKey !== originKey) {
        state.map.panTo(origin);
    }

    state.lastOriginKey = originKey;
    if (state.lastPickedKey === originKey) {
        state.lastPickedKey = null;
    }
}

function setupSplitter(canvas) {
    const handle = canvas.parentElement.querySelector(".latlon-splitter");
    const storageKey = "latlon-map-height";
    const events = new AbortController();
    const options = { signal: events.signal };
    let drag = null;

    function resize(height) {
        if (height === null) {
            canvas.style.removeProperty("--map-height");
        } else {
            const percent = 100 * Math.max(0, height) / window.innerHeight;
            canvas.style.setProperty("--map-height", `${percent}dvh`);
        }
    }
    function saveHeight() {
        resize(canvas.clientHeight);
        try {
            sessionStorage.setItem(storageKey, String(canvas.clientHeight / window.innerHeight));
        } catch {
            // Resizing still works when the browser disables storage.
        }
    }
    try {
        const fraction = Number(sessionStorage.getItem(storageKey));
        if (fraction > 0 && fraction < 1) resize(fraction * window.innerHeight);
    } catch {
        // Keep the CSS default.
    }
    handle.addEventListener("pointerdown", event => {
        if (!event.isPrimary || event.button !== 0) return;
        handle.setPointerCapture(event.pointerId);
        drag = { id: event.pointerId, y: event.clientY, height: canvas.clientHeight };
    }, options);
    handle.addEventListener("pointermove", event => {
        if (drag?.id === event.pointerId) {
            resize(drag.height + event.clientY - drag.y);
        }
    }, options);
    handle.addEventListener("lostpointercapture", event => {
        if (drag?.id !== event.pointerId) return;
        drag = null;
        saveHeight();
    }, options);
    handle.addEventListener("keydown", event => {
        if (!["ArrowUp", "ArrowDown"].includes(event.key)) return;
        event.preventDefault();
        resize(canvas.clientHeight + (event.key === "ArrowUp" ? -24 : 24));
        saveHeight();
    }, options);
    handle.addEventListener("dblclick", () => {
        resize(null);
        try {
            sessionStorage.removeItem(storageKey);
        } catch {
            // No persisted height to reset.
        }
    }, options);
    return () => events.abort();
}

export default function(component) {
    const { data, parentElement, setTriggerValue } = component;
    const canvas = parentElement.querySelector("[data-map-canvas]");
    const fallback = parentElement.querySelector("[data-map-fallback]");
    if (!canvas || !data || !data.origin) return;

    // Keep the live Leaflet map when Streamlit only updates `data`.
    if (canvas.__latlonState && canvas.__latlonState.map && window.L) {
        canvas.__latlonState.setTriggerValue = setTriggerValue;
        updateMapContent(window.L, canvas.__latlonState, data);
        return;
    }

    let disposed = false;

    if (typeof canvas.__latlonCleanup === "function") {
        canvas.__latlonCleanup();
        canvas.__latlonCleanup = null;
    }

    getLeaflet()
        .then((L) => {
            if (disposed || !canvas.isConnected) return;

            if (typeof canvas.__latlonCleanup === "function") {
                canvas.__latlonCleanup();
                canvas.__latlonCleanup = null;
            }
            if (canvas._leaflet_id) {
                canvas._leaflet_id = null;
                canvas.innerHTML = "";
            }

            const origin = [data.origin.lat, data.origin.lon];
            const cleanupSplitter = setupSplitter(canvas);
            const map = L.map(canvas, {
                zoomControl: true,
                dragging: true,
                tap: false,
            }).setView(origin, 15);
            map.createPane("routes").style.zIndex = "390";

            updateVehicleSize(map);
            map.on("zoomend", () => updateVehicleSize(map));
            map.attributionControl.setPrefix(false)

            L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
                maxZoom: 19,
                attribution: "&copy; OpenStreetMap contributors",
            }).addTo(map);

            const originMarker = L.circleMarker(origin, {
                radius: 9,
                color: "#ffffff",
                weight: 2,
                fillColor: "#1d4ed8",
                fillOpacity: 1,
            }).addTo(map);
            const overlayLayer = L.layerGroup().addTo(map);

            const state = {
                map,
                originMarker,
                overlayLayer,
                networkRenderer: L.canvas({ padding: 0.25 }),
                networkLayer: L.layerGroup().addTo(map),
                vehicleLayer: L.layerGroup().addTo(map),
                setTriggerValue,
                isDragging: false,
                lastDragEndAt: 0,
                pointerDownPos: null,
                pointerMoved: false,
                lastOriginKey: null,
                lastOverlayKey: null,
                lastPickedKey: null,
            };

            const onPointerDown = (e) => {
                if (!canvas.contains(e.target)) {
                    state.pointerDownPos = null;
                    return;
                }
                state.pointerDownPos = { x: e.clientX, y: e.clientY };
                state.pointerMoved = false;
            };
            const onPointerMove = (e) => {
                if (!state.pointerDownPos) return;
                if (
                    Math.hypot(
                        e.clientX - state.pointerDownPos.x,
                        e.clientY - state.pointerDownPos.y
                    ) > 5
                ) {
                    state.pointerMoved = true;
                }
            };
            const onPointerUp = () => {
                if (state.pointerMoved) {
                    state.lastDragEndAt = performance.now();
                }
                state.pointerDownPos = null;
            };

            window.addEventListener("pointerdown", onPointerDown, true);
            window.addEventListener("pointermove", onPointerMove, true);
            window.addEventListener("pointerup", onPointerUp, true);

            map.on("dragstart", () => {
                state.isDragging = true;
                state.pointerMoved = true;
            });
            map.on("dragend", () => {
                state.isDragging = false;
                state.lastDragEndAt = performance.now();
            });

            map.on("click", (event) => {
                const ignored = shouldIgnoreMapClick(state, event);
                state.pointerDownPos = null;
                state.pointerMoved = false;
                if (ignored) {
                    return;
                }

                const lat = Number(event.latlng.lat.toFixed(6));
                const lon = Number(event.latlng.lng.toFixed(6));
                state.lastPickedKey = `${lat.toFixed(6)},${lon.toFixed(6)}`;
                state.originMarker.setLatLng([lat, lon]);
                state.originMarker.setPopupContent(
                    buildPopupElement("Выбранная точка", [
                        `${lat.toFixed(6)}, ${lon.toFixed(6)}`,
                    ])
                );
                state.setTriggerValue("picked", { latitude: lat, longitude: lon });
            });

            const resizeObserver = new ResizeObserver(() => {
                map.invalidateSize({ debounceMoveend: true });
                const height = Math.round(100 * canvas.clientHeight / window.innerHeight);
                canvas.parentElement.querySelector(".latlon-splitter")
                    .setAttribute("aria-valuenow", String(height));
            });
            resizeObserver.observe(canvas);

            const cleanup = () => {
                cleanupSplitter();
                resizeObserver.disconnect();
                window.removeEventListener("pointerdown", onPointerDown, true);
                window.removeEventListener("pointermove", onPointerMove, true);
                window.removeEventListener("pointerup", onPointerUp, true);
                map.remove();
                if (canvas.__latlonState === state) {
                    canvas.__latlonState = null;
                }
            };

            canvas.__latlonState = state;
            canvas.__latlonCleanup = cleanup;

            updateMapContent(L, state, data);
        })
        .catch(() => {
            if (!disposed && fallback) {
                canvas.hidden = true;
                fallback.hidden = false;
            }
        });

    return () => {
        disposed = true;
        if (typeof canvas.__latlonCleanup === "function") {
            canvas.__latlonCleanup();
            canvas.__latlonCleanup = null;
        }
    };
}

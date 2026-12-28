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

function updateMapContent(L, state, data) {
    updateNetwork(L, state, data.networks || []);
    state.map.getContainer().classList.toggle("latlon-directions", data.showDirection !== false);
    updateVehicles(L, state, data.vehicles || []);
    const origin = [data.origin.lat, data.origin.lon];
    const originKey = `${origin[0].toFixed(6)},${origin[1].toFixed(6)}`;
    const overlayKey = JSON.stringify({
        places: data.places || [],
        route: data.route || null,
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
        const bounds = L.latLngBounds([origin]);

        const path = data.route?.geometry;
        if (path?.length > 1) {
            const options = {
                interactive: false,
                dashArray: data.route.schematic ? "10 6" : null,
            };
            L.polyline(path, { ...options, color: "#fff", weight: 8 })
                .addTo(state.overlayLayer);
            const line = L.polyline(path, { ...options, color: "#1d4ed8", weight: 5 })
                .addTo(state.overlayLayer);
            bounds.extend(line.getBounds());
            state.originMarker.bringToFront();
        }

        for (const place of data.places || []) {
            const pos = [place.lat, place.lon];
            if (!path?.length) bounds.extend(pos);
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

        if (data.route) {
            const dest = [data.route.lat, data.route.lon];
            bounds.extend(dest);
            const lines = [];
            if (data.route.summary) lines.push(data.route.summary);
            if (data.route.schematic) lines.push("Схема проезда по остановкам");
            if (!path?.length) lines.push("Нет данных о линии маршрута");
            if (data.route.distance && data.route.duration) {
                lines.push(`${data.route.distance}, ~${data.route.duration}`);
            }
            L.circleMarker(dest, {
                radius: 8,
                color: "#ffffff",
                weight: 2,
                fillColor: "#059669",
                fillOpacity: 1,
            })
                .addTo(state.overlayLayer)
                .bindPopup(
                    buildPopupElement(
                        data.route.name || "Цель маршрута",
                        lines
                    )
                );
        }

        if (
            bounds.isValid() &&
            bounds.getNorthEast().distanceTo(bounds.getSouthWest()) > 5
        ) {
            state.map.fitBounds(bounds.pad(0.2), { maxZoom: 16 });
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
            const map = L.map(canvas, {
                zoomControl: true,
                dragging: true,
                tap: false,
            }).setView(origin, 15);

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
            });
            resizeObserver.observe(canvas);

            const cleanup = () => {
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

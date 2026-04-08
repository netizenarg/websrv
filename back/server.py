# server.py
import asyncio
import json
import math
import random
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

# ----------------------------
# Terrain / Noise Utilities
# ----------------------------
def hash_coords(x: int, z: int, seed: int) -> float:
    """Deterministic pseudo-random float from integer coordinates and seed."""
    h = (x * 374761393 + z * 668265263 + seed) & 0xffffffff
    h = (h ^ (h >> 16)) * 0x85ebca6b
    h = (h ^ (h >> 13)) * 0xc2b2ae35
    h = h ^ (h >> 16)
    return (h & 0x7fffffff) / 0x7fffffff  # float in [0,1]

def smoothstep(t: float) -> float:
    return t * t * t * (t * (t * 6 - 15) + 10)

def get_height(x: float, z: float, seed: int) -> float:
    """Procedural height using multi-octave interpolation."""
    def noise(ix: int, iz: int) -> float:
        return hash_coords(ix, iz, seed)

    def interpolated(x: float, z: float) -> float:
        x0 = math.floor(x)
        z0 = math.floor(z)
        x1 = x0 + 1
        z1 = z0 + 1
        fx = x - x0
        fz = z - z0
        ux = smoothstep(fx)
        uz = smoothstep(fz)

        v00 = noise(x0, z0)
        v10 = noise(x1, z0)
        v01 = noise(x0, z1)
        v11 = noise(x1, z1)

        v0 = v00 * (1 - ux) + v10 * ux
        v1 = v01 * (1 - ux) + v11 * ux
        return v0 * (1 - uz) + v1 * uz

    h = 0.0
    freq = 0.02
    amp = 1.0
    for _ in range(4):  # 4 octaves
        h += interpolated(x * freq, z * freq) * amp
        freq *= 2.0
        amp *= 0.5
    # Scale to reasonable world height: range ~ -5 to 15
    return h * 12.0 - 2.0

def get_biome_factor(x: float, z: float, seed: int) -> float:
    """Additional noise for tree placement and mob spawning."""
    return hash_coords(int(x * 0.1), int(z * 0.1), seed + 12345)

# ----------------------------
# Game Entities
# ----------------------------
@dataclass
class Player:
    id: str
    name: str
    x: float = 0.0
    y: float = 1.8
    z: float = 0.0
    rot_y: float = 0.0  # yaw
    health: int = 100
    ammo: int = 30
    kills: int = 0
    last_shot_time: float = 0.0

    @property
    def position(self) -> Tuple[float, float, float]:
        return (self.x, self.y, self.z)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "x": self.x,
            "y": self.y,
            "z": self.z,
            "rot_y": self.rot_y,
            "health": self.health,
            "ammo": self.ammo,
            "kills": self.kills,
        }

@dataclass
class Mob:
    id: str
    x: float
    z: float
    health: int = 30
    target_player_id: Optional[str] = None
    move_dir: Tuple[float, float] = (0.0, 0.0)

    @property
    def y(self) -> float:
        return get_height(self.x, self.z, WORLD_SEED) + 0.5

    @property
    def position(self) -> Tuple[float, float, float]:
        return (self.x, self.y, self.z)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "x": self.x,
            "z": self.z,
            "health": self.health,
        }

@dataclass
class Loot:
    id: str
    x: float
    z: float
    loot_type: str  # "ammo" or "health"
    expire_time: float

    @property
    def y(self) -> float:
        return get_height(self.x, self.z, WORLD_SEED) + 0.4

    @property
    def position(self) -> Tuple[float, float, float]:
        return (self.x, self.y, self.z)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "x": self.x,
            "z": self.z,
            "type": self.loot_type,
        }

# ----------------------------
# Game State Manager
# ----------------------------
class GameServer:
    def __init__(self, world_seed: int):
        self.world_seed = world_seed
        self.players: Dict[str, Player] = {}
        self.mobs: Dict[str, Mob] = {}
        self.loots: Dict[str, Loot] = {}
        self.next_mob_id = 1
        self.next_loot_id = 1
        self.running = True
        self._init_world()

    def _init_world(self):
        """Spawn initial mobs across the world."""
        for _ in range(12):
            x = random.uniform(-60, 60)
            z = random.uniform(-60, 60)
            # Avoid spawning too high or inside steep cliffs (just aesthetic)
            y_ground = get_height(x, z, self.world_seed)
            if -2 < y_ground < 10:
                mob_id = f"mob_{self.next_mob_id}"
                self.next_mob_id += 1
                self.mobs[mob_id] = Mob(id=mob_id, x=x, z=z, health=30)

    def add_player(self, player_id: str, name: str) -> Player:
        # Find spawn location: within radius, on ground
        for _ in range(50):
            x = random.uniform(-40, 40)
            z = random.uniform(-40, 40)
            y_ground = get_height(x, z, self.world_seed)
            if -1 < y_ground < 12 and not self._is_colliding_with_other_players(x, z, player_id):
                player = Player(id=player_id, name=name, x=x, y=y_ground + 1.8, z=z)
                self.players[player_id] = player
                return player
        # Fallback spawn
        player = Player(id=player_id, name=name, x=0, y=get_height(0, 0, self.world_seed) + 1.8, z=0)
        self.players[player_id] = player
        return player

    def _is_colliding_with_other_players(self, x: float, z: float, exclude_id: str) -> bool:
        for pid, p in self.players.items():
            if pid != exclude_id:
                if math.hypot(p.x - x, p.z - z) < 1.5:
                    return True
        return False

    def remove_player(self, player_id: str):
        if player_id in self.players:
            del self.players[player_id]

    def update_movement(self, player_id: str, move_data: dict):
        if player_id not in self.players:
            return
        p = self.players[player_id]
        dt = min(move_data.get("dt", 0.033), 0.1)
        forward = move_data.get("forward", 0.0)
        right = move_data.get("right", 0.0)
        # Rotation
        p.rot_y += move_data.get("mouse_dx", 0.0) * 0.003
        # Movement speed
        speed = 7.0 * dt
        dx = (forward * math.cos(p.rot_y) + right * math.sin(p.rot_y)) * speed
        dz = (forward * math.sin(p.rot_y) - right * math.cos(p.rot_y)) * speed
        new_x = p.x + dx
        new_z = p.z + dz
        # Terrain collision
        ground_y = get_height(new_x, new_z, self.world_seed)
        if ground_y + 1.5 < p.y + 0.5:  # not falling through
            p.x = new_x
            p.z = new_z
            p.y = ground_y + 1.8
        # Simple boundary
        p.x = max(-90, min(90, p.x))
        p.z = max(-90, min(90, p.z))

    def handle_shoot(self, player_id: str, ray_origin: Tuple[float, float, float], ray_dir: Tuple[float, float, float], current_time: float):
        if player_id not in self.players:
            return False
        p = self.players[player_id]
        if p.ammo <= 0:
            return False
        if current_time - p.last_shot_time < 0.3:
            return False
        p.ammo -= 1
        p.last_shot_time = current_time

        # Raycast against mobs
        closest_mob = None
        closest_dist = 50.0
        for mob in self.mobs.values():
            mob_pos = mob.position
            # Simple sphere raycast
            ox, oy, oz = ray_origin
            dx, dy, dz = ray_dir
            vx = mob_pos[0] - ox
            vy = mob_pos[1] - oy
            vz = mob_pos[2] - oz
            t = vx*dx + vy*dy + vz*dz
            if t < 0:
                continue
            hit_x = ox + dx*t
            hit_y = oy + dy*t
            hit_z = oz + dz*t
            dist2 = (hit_x - mob_pos[0])**2 + (hit_y - mob_pos[1])**2 + (hit_z - mob_pos[2])**2
            if dist2 < 0.5*0.5 and t < closest_dist:
                closest_dist = t
                closest_mob = mob
        if closest_mob:
            closest_mob.health -= 25
            if closest_mob.health <= 0:
                # Mob dies, drop loot
                self._drop_loot(closest_mob.x, closest_mob.z, current_time + 10.0)
                del self.mobs[closest_mob.id]
                p.kills += 1
                # Respawn mob elsewhere
                self._spawn_mob_elsewhere()
            return True
        return False

    def _drop_loot(self, x: float, z: float, expire_time: float):
        loot_type = "ammo" if random.random() < 0.6 else "health"
        loot_id = f"loot_{self.next_loot_id}"
        self.next_loot_id += 1
        self.loots[loot_id] = Loot(id=loot_id, x=x, z=z, loot_type=loot_type, expire_time=expire_time)

    def _spawn_mob_elsewhere(self):
        for _ in range(20):
            x = random.uniform(-60, 60)
            z = random.uniform(-60, 60)
            y_ground = get_height(x, z, self.world_seed)
            if -2 < y_ground < 10:
                mob_id = f"mob_{self.next_mob_id}"
                self.next_mob_id += 1
                self.mobs[mob_id] = Mob(id=mob_id, x=x, z=z, health=30)
                return
        # fallback
        mob_id = f"mob_{self.next_mob_id}"
        self.next_mob_id += 1
        self.mobs[mob_id] = Mob(id=mob_id, x=0, z=0, health=30)

    def update_mobs(self, current_time: float):
        """Move mobs towards nearest player, attack, and simple AI."""
        for mob in list(self.mobs.values()):
            # Find closest player
            closest_p = None
            closest_dist = 20.0
            for p in self.players.values():
                dist = math.hypot(mob.x - p.x, mob.z - p.z)
                if dist < closest_dist:
                    closest_dist = dist
                    closest_p = p
            if closest_p and closest_dist < 15:
                # Move towards player
                angle = math.atan2(closest_p.z - mob.z, closest_p.x - mob.x)
                speed = 2.5 * 0.033
                new_x = mob.x + math.cos(angle) * speed
                new_z = mob.z + math.sin(angle) * speed
                # Terrain height
                mob.x = max(-85, min(85, new_x))
                mob.z = max(-85, min(85, new_z))
                # Attack player
                if closest_dist < 1.2 and current_time % 1.0 < 0.05:  # approx 1 hit per second
                    closest_p.health -= 8
                    if closest_p.health <= 0:
                        # Respawn player after death
                        closest_p.health = 100
                        closest_p.ammo = 30
                        closest_p.x, closest_p.z = 0, 0
                        closest_p.y = get_height(0, 0, self.world_seed) + 1.8
            else:
                # Random wander
                if random.random() < 0.02:
                    angle = random.uniform(0, math.pi*2)
                    mob.move_dir = (math.cos(angle), math.sin(angle))
                mob.x += mob.move_dir[0] * 1.5 * 0.033
                mob.z += mob.move_dir[1] * 1.5 * 0.033
                mob.x = max(-85, min(85, mob.x))
                mob.z = max(-85, min(85, mob.z))

    def update_loot(self, current_time: float):
        """Remove expired loot and handle player collection."""
        for loot in list(self.loots.values()):
            if current_time > loot.expire_time:
                del self.loots[loot.id]
                continue
            # Check collection by players
            for p in self.players.values():
                if math.hypot(p.x - loot.x, p.z - loot.z) < 1.0:
                    if loot.loot_type == "ammo":
                        p.ammo += 15
                    elif loot.loot_type == "health":
                        p.health = min(100, p.health + 25)
                    del self.loots[loot.id]
                    break

    def get_state(self) -> dict:
        return {
            "players": {pid: p.to_dict() for pid, p in self.players.items()},
            "mobs": [mob.to_dict() for mob in self.mobs.values()],
            "loots": [loot.to_dict() for loot in self.loots.values()],
        }

# ----------------------------
# FastAPI + WebSocket Server
# ----------------------------
app = FastAPI()
WORLD_SEED = random.randint(1, 1000000)
game_server = GameServer(WORLD_SEED)

class ConnectionManager:
    def __init__(self):
        self.active_connections: Dict[str, WebSocket] = {}
        self.player_names: Dict[str, str] = {}

    async def connect(self, websocket: WebSocket, player_id: str):
        await websocket.accept()
        self.active_connections[player_id] = websocket

    def disconnect(self, player_id: str):
        if player_id in self.active_connections:
            del self.active_connections[player_id]
        if player_id in self.player_names:
            del self.player_names[player_id]
        game_server.remove_player(player_id)

    async def broadcast(self, data: dict):
        for conn in self.active_connections.values():
            try:
                await conn.send_json(data)
            except:
                pass

manager = ConnectionManager()

async def game_loop():
    """Background task that updates game state and broadcasts every 0.033s (~30Hz)."""
    import time
    last_update = time.time()
    while True:
        now = time.time()
        dt = min(now - last_update, 0.1)
        if dt > 0:
            # Update mobs and loot
            game_server.update_mobs(now)
            game_server.update_loot(now)
            state = game_server.get_state()
            await manager.broadcast({"type": "state", "data": state})
        last_update = now
        await asyncio.sleep(0.033)

@app.on_event("startup")
async def startup():
    asyncio.create_task(game_loop())

@app.get("/")
async def get():
    html_content = """
    <!DOCTYPE html>
    <html lang="en">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0, user-scalable=no">
        <title>Multiplayer FPS Shooter - Procedural World</title>
        <style>
            body { margin: 0; overflow: hidden; font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif; }
            #ui {
                position: absolute;
                top: 20px;
                left: 20px;
                color: white;
                background: rgba(0,0,0,0.6);
                padding: 10px 15px;
                border-radius: 8px;
                pointer-events: none;
                z-index: 10;
                font-size: 14px;
                backdrop-filter: blur(4px);
            }
            #health-bar {
                width: 200px;
                height: 12px;
                background: #550000;
                border-radius: 4px;
                margin-top: 5px;
                overflow: hidden;
            }
            #health-fill {
                width: 100%;
                height: 100%;
                background: #ff3333;
                transition: width 0.2s;
            }
            #ammo {
                margin-top: 8px;
                font-weight: bold;
            }
            #kills {
                margin-top: 5px;
            }
            #crosshair {
                position: absolute;
                top: 50%;
                left: 50%;
                width: 20px;
                height: 20px;
                transform: translate(-50%, -50%);
                border: 2px solid white;
                border-radius: 50%;
                pointer-events: none;
                z-index: 20;
            }
            #info {
                position: absolute;
                bottom: 20px;
                left: 20px;
                color: white;
                background: rgba(0,0,0,0.5);
                padding: 5px 10px;
                border-radius: 6px;
                font-size: 12px;
                pointer-events: none;
            }
            @keyframes hitEffect {
                0% { background-color: rgba(255,0,0,0.3); }
                100% { background-color: transparent; }
            }
            .hit-flash {
                position: absolute;
                top: 0;
                left: 0;
                width: 100%;
                height: 100%;
                pointer-events: none;
                animation: hitEffect 0.2s ease-out;
                z-index: 5;
            }
        </style>
    </head>
    <body>
        <div id="ui">
            <div>HEALTH</div>
            <div id="health-bar"><div id="health-fill" style="width:100%"></div></div>
            <div id="ammo">🔫 AMMO: 30</div>
            <div id="kills">💀 KILLS: 0</div>
        </div>
        <div id="crosshair"></div>
        <div id="info">🎮 WASD move | Mouse aim | Click to shoot | Procedural world + Mobs + Loot</div>
        <script type="importmap">
            {
                "imports": {
                    "three": "https://unpkg.com/three@0.128.0/build/three.module.js"
                }
            }
        </script>
        <script type="module">
            import * as THREE from 'three';

            // ---------- Networking ----------
            const ws = new WebSocket(`ws://${window.location.host}/ws`);
            let playerId = null;
            let localPlayer = null;
            let otherPlayers = new Map(); // id -> { mesh, healthBar, nameTag }
            let mobMeshes = new Map();
            let lootMeshes = new Map();
            let worldSeed = 0;
            
            // Game state
            let playerHealth = 100;
            let playerAmmo = 30;
            let playerKills = 0;
            let lastShootTime = 0;
            
            // Input state
            const keyState = { w: false, s: false, a: false, d: false, space: false };
            let mouseX = 0, mouseY = 0;
            let yaw = 0, pitch = 0;
            let lastTimestamp = 0;
            
            // Three.js globals
            const scene = new THREE.Scene();
            scene.background = new THREE.Color(0x87CEEB);
            scene.fog = new THREE.FogExp2(0x87CEEB, 0.008);
            const camera = new THREE.PerspectiveCamera(75, window.innerWidth / window.innerHeight, 0.1, 1000);
            const renderer = new THREE.WebGLRenderer({ antialias: true });
            renderer.setSize(window.innerWidth, window.innerHeight);
            renderer.shadowMap.enabled = true;
            document.body.appendChild(renderer.domElement);
            
            // Lighting
            const ambientLight = new THREE.AmbientLight(0x404060);
            scene.add(ambientLight);
            const sunLight = new THREE.DirectionalLight(0xfff5d1, 1.2);
            sunLight.position.set(50, 100, 20);
            sunLight.castShadow = true;
            sunLight.receiveShadow = false;
            scene.add(sunLight);
            const fillLight = new THREE.PointLight(0x556688, 0.5);
            fillLight.position.set(0, 10, 0);
            scene.add(fillLight);
            
            // Terrain generation (must match server's get_height)
            function hashCoord(x, z, seed) {
                let h = (x * 374761393 + z * 668265263 + seed) >>> 0;
                h = (h ^ (h >>> 16)) * 0x85ebca6b;
                h = (h ^ (h >>> 13)) * 0xc2b2ae35;
                h = h ^ (h >>> 16);
                return (h & 0x7fffffff) / 0x7fffffff;
            }
            function smoothstep(t) { return t * t * t * (t * (t * 6 - 15) + 10); }
            function getHeight(x, z, seed) {
                function noise(ix, iz) { return hashCoord(ix, iz, seed); }
                function interpolated(xx, zz) {
                    const x0 = Math.floor(xx), z0 = Math.floor(zz);
                    const x1 = x0 + 1, z1 = z0 + 1;
                    const fx = xx - x0, fz = zz - z0;
                    const ux = smoothstep(fx), uz = smoothstep(fz);
                    const v00 = noise(x0, z0);
                    const v10 = noise(x1, z0);
                    const v01 = noise(x0, z1);
                    const v11 = noise(x1, z1);
                    const v0 = v00 * (1-ux) + v10 * ux;
                    const v1 = v01 * (1-ux) + v11 * ux;
                    return v0 * (1-uz) + v1 * uz;
                }
                let h = 0, freq = 0.02, amp = 1.0;
                for (let i = 0; i < 4; i++) {
                    h += interpolated(x * freq, z * freq) * amp;
                    freq *= 2;
                    amp *= 0.5;
                }
                return h * 12 - 2;
            }
            
            // Build terrain mesh
            function buildTerrain(seed) {
                const width = 180, depth = 180;
                const segments = 180;
                const geometry = new THREE.BufferGeometry();
                const vertices = [];
                const normals = [];
                const indices = [];
                const step = width / segments;
                for (let i = 0; i <= segments; i++) {
                    const x = -width/2 + i * step;
                    for (let j = 0; j <= segments; j++) {
                        const z = -depth/2 + j * step;
                        const y = getHeight(x, z, seed);
                        vertices.push(x, y, z);
                        // Simple normal approximation
                        const hL = getHeight(x - step, z, seed);
                        const hR = getHeight(x + step, z, seed);
                        const hD = getHeight(x, z - step, seed);
                        const hU = getHeight(x, z + step, seed);
                        let nx = hL - hR;
                        let nz = hD - hU;
                        let ny = 2.0;
                        let len = Math.hypot(nx, ny, nz);
                        if (len > 0) { nx /= len; ny /= len; nz /= len; }
                        normals.push(nx, ny, nz);
                    }
                }
                for (let i = 0; i < segments; i++) {
                    for (let j = 0; j < segments; j++) {
                        const a = i * (segments+1) + j;
                        const b = i * (segments+1) + j + 1;
                        const c = (i+1) * (segments+1) + j;
                        const d = (i+1) * (segments+1) + j + 1;
                        indices.push(a, b, c);
                        indices.push(b, d, c);
                    }
                }
                geometry.setAttribute('position', new THREE.BufferAttribute(new Float32Array(vertices), 3));
                geometry.setAttribute('normal', new THREE.BufferAttribute(new Float32Array(normals), 3));
                geometry.setIndex(indices);
                const material = new THREE.MeshStandardMaterial({ color: 0x6b8e23, roughness: 0.7, metalness: 0.1, flatShading: false });
                const terrain = new THREE.Mesh(geometry, material);
                terrain.receiveShadow = true;
                terrain.castShadow = false;
                scene.add(terrain);
                return terrain;
            }
            
            // Trees
            function addTrees(seed) {
                const treeGroup = new THREE.Group();
                const trunkMat = new THREE.MeshStandardMaterial({ color: 0x8B5A2B });
                const foliageMat = new THREE.MeshStandardMaterial({ color: 0x3c9e3c });
                for (let i = -70; i <= 70; i+=5) {
                    for (let j = -70; j <= 70; j+=5) {
                        const r = hashCoord(i, j, seed+999) * 0.9 + 0.1;
                        if (r > 0.88 && Math.hypot(i, j) > 15) {
                            const x = i + (Math.random() - 0.5)*2;
                            const z = j + (Math.random() - 0.5)*2;
                            const y = getHeight(x, z, seed);
                            if (y > -1 && y < 12) {
                                const trunk = new THREE.Mesh(new THREE.BoxGeometry(0.8, 1.4, 0.8), trunkMat);
                                trunk.position.set(x, y+0.7, z);
                                trunk.castShadow = true;
                                const foliage = new THREE.Mesh(new THREE.ConeGeometry(0.7, 1.2, 6), foliageMat);
                                foliage.position.set(x, y+1.4, z);
                                foliage.castShadow = true;
                                treeGroup.add(trunk, foliage);
                            }
                        }
                    }
                }
                scene.add(treeGroup);
            }
            
            // Mob visual
            function createMobMesh() {
                const group = new THREE.Group();
                const body = new THREE.Mesh(new THREE.BoxGeometry(0.8, 0.8, 0.8), new THREE.MeshStandardMaterial({ color: 0xaa4444 }));
                body.castShadow = true;
                const eyeL = new THREE.Mesh(new THREE.SphereGeometry(0.12), new THREE.MeshStandardMaterial({ color: 0xffffff }));
                eyeL.position.set(-0.25, 0.25, 0.45);
                const eyeR = new THREE.Mesh(new THREE.SphereGeometry(0.12), new THREE.MeshStandardMaterial({ color: 0xffffff }));
                eyeR.position.set(0.25, 0.25, 0.45);
                const pupil = new THREE.Mesh(new THREE.SphereGeometry(0.06), new THREE.MeshStandardMaterial({ color: 0x000000 }));
                pupil.position.set(0, 0, 0.07);
                eyeL.add(pupil.clone());
                eyeR.add(pupil.clone());
                group.add(body, eyeL, eyeR);
                return group;
            }
            
            // Loot visual
            function createLootMesh(type) {
                const color = type === 'ammo' ? 0xffaa44 : 0x44ffaa;
                const geom = new THREE.BoxGeometry(0.5, 0.5, 0.5);
                const mat = new THREE.MeshStandardMaterial({ color, emissive: 0x442200 });
                const mesh = new THREE.Mesh(geom, mat);
                mesh.castShadow = true;
                return mesh;
            }
            
            // Player visuals (for other players)
            function createPlayerMesh() {
                const group = new THREE.Group();
                const body = new THREE.Mesh(new THREE.BoxGeometry(0.6, 1.2, 0.6), new THREE.MeshStandardMaterial({ color: 0x3a86ff }));
                body.castShadow = true;
                const head = new THREE.Mesh(new THREE.SphereGeometry(0.4), new THREE.MeshStandardMaterial({ color: 0xffccaa }));
                head.position.y = 0.9;
                head.castShadow = true;
                group.add(body, head);
                return group;
            }
            
            // WebSocket handlers
            ws.onopen = () => {
                console.log("Connected to server");
                setInterval(() => {
                    if (!localPlayer) return;
                    const now = performance.now() / 1000;
                    let dt = Math.min(0.033, now - lastTimestamp);
                    lastTimestamp = now;
                    let forward = 0, right = 0;
                    if (keyState.w) forward += 1;
                    if (keyState.s) forward -= 1;
                    if (keyState.d) right += 1;
                    if (keyState.a) right -= 1;
                    ws.send(JSON.stringify({
                        type: "move",
                        forward, right,
                        mouse_dx: mouseX, mouse_dy: mouseY,
                        dt: dt
                    }));
                    mouseX = 0; mouseY = 0;
                }, 33);
            };
            
            ws.onmessage = (event) => {
                const msg = JSON.parse(event.data);
                if (msg.type === "init") {
                    playerId = msg.playerId;
                    worldSeed = msg.worldSeed;
                    // Build world
                    buildTerrain(worldSeed);
                    addTrees(worldSeed);
                    // Local player start position will be set by server later
                } else if (msg.type === "state") {
                    const state = msg.data;
                    // Update local player info
                    if (playerId && state.players[playerId]) {
                        const p = state.players[playerId];
                        playerHealth = p.health;
                        playerAmmo = p.ammo;
                        playerKills = p.kills;
                        document.getElementById('health-fill').style.width = `${Math.max(0, playerHealth)}%`;
                        document.getElementById('ammo').innerHTML = `🔫 AMMO: ${playerAmmo}`;
                        document.getElementById('kills').innerHTML = `💀 KILLS: ${playerKills}`;
                        if (!localPlayer) {
                            localPlayer = p;
                            camera.position.set(p.x, p.y, p.z);
                            yaw = p.rot_y;
                        } else {
                            // Server updates position (movement is client-predicted but we sync)
                            localPlayer = p;
                            // Don't instantly snap camera, but update position smoothly
                            camera.position.lerp(new THREE.Vector3(p.x, p.y, p.z), 0.5);
                        }
                    }
                    // Update other players
                    for (const [id, data] of Object.entries(state.players)) {
                        if (id === playerId) continue;
                        let obj = otherPlayers.get(id);
                        if (!obj) {
                            const mesh = createPlayerMesh();
                            scene.add(mesh);
                            obj = { mesh, healthBar: null };
                            otherPlayers.set(id, obj);
                        }
                        obj.mesh.position.set(data.x, data.y, data.z);
                        obj.mesh.rotation.y = data.rot_y;
                    }
                    // Remove disconnected players
                    for (const [id] of otherPlayers) {
                        if (!state.players[id]) {
                            scene.remove(otherPlayers.get(id).mesh);
                            otherPlayers.delete(id);
                        }
                    }
                    // Update mobs
                    const mobSet = new Set();
                    for (const mob of state.mobs) {
                        mobSet.add(mob.id);
                        let mesh = mobMeshes.get(mob.id);
                        if (!mesh) {
                            mesh = createMobMesh();
                            scene.add(mesh);
                            mobMeshes.set(mob.id, mesh);
                        }
                        mesh.position.set(mob.x, getHeight(mob.x, mob.z, worldSeed) + 0.5, mob.z);
                        // Health color based on health %
                        const healthPercent = mob.health / 30;
                        mesh.children[0].material.color.setHex(healthPercent > 0.5 ? 0xaa4444 : 0xaa2222);
                    }
                    for (const [id, mesh] of mobMeshes) {
                        if (!mobSet.has(id)) {
                            scene.remove(mesh);
                            mobMeshes.delete(id);
                        }
                    }
                    // Update loot
                    const lootSet = new Set();
                    for (const loot of state.loots) {
                        lootSet.add(loot.id);
                        let mesh = lootMeshes.get(loot.id);
                        if (!mesh) {
                            mesh = createLootMesh(loot.type);
                            scene.add(mesh);
                            lootMeshes.set(loot.id, mesh);
                        }
                        mesh.position.set(loot.x, getHeight(loot.x, loot.z, worldSeed) + 0.3, loot.z);
                        mesh.rotation.y += 0.02;
                    }
                    for (const [id, mesh] of lootMeshes) {
                        if (!lootSet.has(id)) {
                            scene.remove(mesh);
                            lootMeshes.delete(id);
                        }
                    }
                }
            };
            
            // Input handling
            window.addEventListener('keydown', (e) => {
                const k = e.key.toLowerCase();
                if (k === 'w') keyState.w = true;
                if (k === 's') keyState.s = true;
                if (k === 'a') keyState.a = true;
                if (k === 'd') keyState.d = true;
                if (k === ' ') { keyState.space = true; e.preventDefault(); }
            });
            window.addEventListener('keyup', (e) => {
                const k = e.key.toLowerCase();
                if (k === 'w') keyState.w = false;
                if (k === 's') keyState.s = false;
                if (k === 'a') keyState.a = false;
                if (k === 'd') keyState.d = false;
                if (k === ' ') keyState.space = false;
            });
            renderer.domElement.addEventListener('click', () => {
                renderer.domElement.requestPointerLock();
            });
            document.addEventListener('pointerlockchange', () => {
                if (document.pointerLockElement === renderer.domElement) {
                    document.addEventListener('mousemove', onMouseMove);
                } else {
                    document.removeEventListener('mousemove', onMouseMove);
                }
            });
            function onMouseMove(e) {
                mouseX += e.movementX;
                mouseY += e.movementY;
                yaw -= e.movementX * 0.002;
                pitch -= e.movementY * 0.002;
                pitch = Math.max(-Math.PI/2.2, Math.min(Math.PI/2.2, pitch));
                camera.rotation.order = 'YXZ';
                camera.rotation.y = yaw;
                camera.rotation.x = pitch;
            }
            // Shooting
            renderer.domElement.addEventListener('mousedown', (e) => {
                if (e.button !== 0) return;
                const now = performance.now() / 1000;
                if (now - lastShootTime < 0.25) return;
                lastShootTime = now;
                if (playerAmmo <= 0) return;
                // Ray from camera
                const direction = new THREE.Vector3(0, 0, -1).applyQuaternion(camera.quaternion);
                const origin = camera.position.clone();
                ws.send(JSON.stringify({
                    type: "shoot",
                    origin: [origin.x, origin.y, origin.z],
                    direction: [direction.x, direction.y, direction.z]
                }));
                // Visual flash
                const flash = document.createElement('div');
                flash.className = 'hit-flash';
                document.body.appendChild(flash);
                setTimeout(() => flash.remove(), 200);
            });
            
            // Animation loop
            function animate() {
                requestAnimationFrame(animate);
                if (localPlayer) {
                    // Smooth camera follow (server updates player pos but we also lerp)
                    const targetPos = new THREE.Vector3(localPlayer.x, localPlayer.y, localPlayer.z);
                    camera.position.lerp(targetPos, 0.3);
                }
                renderer.render(scene, camera);
            }
            animate();
            
            // Send initial join message after handshake
            ws.onopen = () => {
                ws.send(JSON.stringify({ type: "join", name: "Soldier_" + Math.floor(Math.random()*1000) }));
            };
        </script>
    </body>
    </html>
    """
    return HTMLResponse(html_content)

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    player_id = str(uuid.uuid4())
    await manager.connect(websocket, player_id)
    try:
        # Wait for join message
        data = await websocket.receive_json()
        if data.get("type") == "join":
            name = data.get("name", "Player")
            player = game_server.add_player(player_id, name)
            await websocket.send_json({
                "type": "init",
                "playerId": player_id,
                "worldSeed": WORLD_SEED,
                "player": player.to_dict()
            })
            # Broadcast initial state
            await manager.broadcast({"type": "state", "data": game_server.get_state()})
        else:
            await websocket.close()
            return
        
        while True:
            msg = await websocket.receive_json()
            msg_type = msg.get("type")
            if msg_type == "move":
                game_server.update_movement(player_id, msg)
            elif msg_type == "shoot":
                origin = tuple(msg["origin"])
                direction = tuple(msg["direction"])
                game_server.handle_shoot(player_id, origin, direction, asyncio.get_event_loop().time())
    except WebSocketDisconnect:
        manager.disconnect(player_id)
        await manager.broadcast({"type": "state", "data": game_server.get_state()})
    except Exception as e:
        print("Error:", e)
        manager.disconnect(player_id)

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
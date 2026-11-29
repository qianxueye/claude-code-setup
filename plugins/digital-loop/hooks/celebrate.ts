// A short celebration laid over the scene: pixel bursts in the theme's warm colors at the edges, and Clawd hopping.
// Each burst plays once and starts 1 s after the one before, so the picture never flashes faster than once a second.

export const SHOW_MS = 7000

type Burst = { x: number; y: number; color: string; delay: number; reach: number }

// Picture units (2560 x 1600). Bursts keep to the empty left side and the sky above the portrait, off her face and hair.
const BURSTS: readonly Burst[] = [
  { x: 330, y: 330, color: '#e8834a', delay: 0, reach: 210 },
  { x: 2380, y: 170, color: '#f6ede1', delay: 1, reach: 160 },
  { x: 1280, y: 120, color: '#e0a84a', delay: 2, reach: 130 },
  { x: 280, y: 1080, color: '#d97757', delay: 3, reach: 200 },
  { x: 1760, y: 130, color: '#ed9359', delay: 4, reach: 120 },
  { x: 620, y: 720, color: '#e0a84a', delay: 5, reach: 170 },
]

const PIXEL = 22
const RAYS = 12
const RINGS = 4

// A ring lights up as the burst opens outward, holds, dims, then goes; steps keep the pixel look.
const STYLE =
  '<style>' +
  '.dl-px{opacity:0;animation:dl-px 1.6s steps(1) both}' +
  '@keyframes dl-px{0%{opacity:0}8%{opacity:1}45%{opacity:.55}70%{opacity:.25}85%,100%{opacity:0}}' +
  '.cc-official-frame{animation:cc-official-flipbook 8s steps(1) infinite,dl-hop .7s steps(1) 10}' +
  '@keyframes dl-hop{0%{transform:translateY(0)}35%{transform:translateY(-22px)}70%{transform:translateY(-8px)}100%{transform:translateY(0)}}' +
  '@media (prefers-reduced-motion: reduce){.dl-px{animation:none;opacity:0}.cc-official-frame{animation:none}}' +
  '</style>'

function burst(spot: Burst): string {
  const rings: string[] = []

  for (let ring = 1; ring <= RINGS; ring += 1) {
    const radius = (spot.reach * ring) / RINGS
    const squares: string[] = []

    for (let ray = 0; ray < RAYS; ray += 1) {
      // Odd rays stop one ring short, so the burst reads as a star and not a disc.
      if (ray % 2 === 1 && ring === RINGS) {
        continue
      }
      const angle = (ray / RAYS) * Math.PI * 2 + (ring % 2) * 0.06
      const cx = Math.round((spot.x + Math.cos(angle) * radius) / PIXEL) * PIXEL
      const cy = Math.round((spot.y + Math.sin(angle) * radius) / PIXEL) * PIXEL
      const size = ring === RINGS ? PIXEL * 0.7 : PIXEL
      squares.push(`<rect x="${cx - size / 2}" y="${cy - size / 2}" width="${size}" height="${size}"/>`)
    }
    const delay = (spot.delay + (ring - 1) * 0.1).toFixed(2)
    rings.push(`<g class="dl-px" style="animation-delay:${delay}s">${squares.join('')}</g>`)
  }
  const core = PIXEL * 2
  const center = `<g class="dl-px" style="animation-delay:${spot.delay.toFixed(2)}s"><rect x="${spot.x - core / 2}" y="${spot.y - core / 2}" width="${core}" height="${core}" fill="#fff6ea"/></g>`

  return `<g fill="${spot.color}">${center}${rings.join('')}</g>`
}

const LAYER = STYLE + BURSTS.map(burst).join('')

/** The scene with the celebration drawn over it, as one document. */
export function withCelebration(scene: string): string {
  const end = scene.lastIndexOf('</svg>')

  return end === -1 ? scene : scene.slice(0, end) + LAYER + '</svg>'
}

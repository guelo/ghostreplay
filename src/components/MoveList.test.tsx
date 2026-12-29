import { useState } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, userEvent } from '../test/utils'
import MoveList from './MoveList'
import type { VariationTree, VarNode, VariationNodeId } from '../types/variationTree'
import type { NavigateUpResult } from '../hooks/useVariationTree'

// jsdom doesn't implement scrollIntoView
Element.prototype.scrollIntoView = vi.fn()

const noop = () => {}

afterEach(() => {
  vi.restoreAllMocks()
})

type RectSpec = {
  top: number
  height: number
  left?: number
  width?: number
}

function makeRect({ top, height, left = 0, width = 160 }: RectSpec): DOMRect {
  return {
    x: left,
    y: top,
    top,
    left,
    width,
    height,
    right: left + width,
    bottom: top + height,
    toJSON: () => '',
  } as DOMRect
}

function installAnimationFrameQueue() {
  const callbacks = new Map<number, FrameRequestCallback>()
  let nextId = 1

  vi.spyOn(window, 'requestAnimationFrame').mockImplementation((cb) => {
    const id = nextId++
    callbacks.set(id, cb)
    return id
  })

  vi.spyOn(window, 'cancelAnimationFrame').mockImplementation((id) => {
    callbacks.delete(id)
  })

  return {
    clear() {
      callbacks.clear()
    },
    flushAll() {
      const pending = [...callbacks.entries()]
      callbacks.clear()
      for (const [, cb] of pending) {
        cb(0)
      }
    },
  }
}

function setMoveListScrollMetrics(
  container: HTMLDivElement,
  {
    containerTop,
    clientHeight,
    headerHeight,
    initialScrollTop,
  }: {
    containerTop: number
    clientHeight: number
    headerHeight: number
    initialScrollTop: number
  },
) {
  let scrollTop = initialScrollTop
  const scrollTo = vi.fn(({ top }: ScrollToOptions) => {
    scrollTop = top ?? scrollTop
  })

  Object.defineProperty(container, 'clientHeight', {
    configurable: true,
    value: clientHeight,
  })
  Object.defineProperty(container, 'scrollTop', {
    configurable: true,
    get: () => scrollTop,
    set: (value: number) => {
      scrollTop = value
    },
  })
  Object.defineProperty(container, 'scrollTo', {
    configurable: true,
    value: scrollTo,
  })

  vi
    .spyOn(container, 'getBoundingClientRect')
    .mockReturnValue(makeRect({ top: containerTop, height: clientHeight }))

  for (const header of container.querySelectorAll('.move-list-header')) {
    vi
      .spyOn(header, 'getBoundingClientRect')
      .mockReturnValue(makeRect({ top: containerTop, height: headerHeight }))
  }

  return {
    scrollTo,
    getScrollTop: () => scrollTop,
  }
}

function mockTargetRect(
  element: Element,
  {
    containerTop,
    contentTop,
    initialScrollTop,
    height,
  }: {
    containerTop: number
    contentTop: number
    initialScrollTop: number
    height: number
  },
) {
  vi.spyOn(element, 'getBoundingClientRect').mockReturnValue(
    makeRect({
      top: containerTop + contentTop - initialScrollTop,
      height,
    }),
  )
}

/**
 * Render MoveList and return the eval text for each move cell.
 */
function renderAndGetEvals(
  moves: Array<{
    san: string
    eval?: number | null
    classification?: null
  }>,
  currentIndex: number | null = null,
) {
  const { container } = render(
    <MoveList moves={moves} currentIndex={currentIndex} onNavigate={noop} />,
  )
  const evalSpans = container.querySelectorAll('.move-eval')
  return Array.from(evalSpans).map((el) => el.textContent ?? '')
}

function renderAndGetHeaderEval(
  moves: Array<{
    san: string
    eval?: number | null
    classification?: null
  }>,
  currentIndex: number | null = null,
) {
  const { container } = render(
    <MoveList moves={moves} currentIndex={currentIndex} onNavigate={noop} />,
  )
  const header = container.querySelector('.move-list-header-eval')
  return header?.textContent ?? ''
}

describe('MoveList position actions', () => {
  it('renders the copy action in move-list-actions and fires it', () => {
    const onCopyPosition = vi.fn()
    const { getByRole } = render(
      <MoveList
        moves={[]}
        currentIndex={null}
        onNavigate={noop}
        onCopyPosition={onCopyPosition}
      />,
    )

    const copyButton = getByRole('button', { name: 'Copy position FEN' })
    expect(copyButton.closest('.move-list-actions')).not.toBeNull()
    fireEvent.click(copyButton)
    expect(onCopyPosition).toHaveBeenCalledTimes(1)
  })
})

describe('MoveList opponent header', () => {
  it.each(['white', 'black'] as const)(
    'names the opponent of an imported game when the player is %s',
    (playerColor) => {
      const { getByText, queryByText } = render(
        <MoveList
          moves={[{ san: 'e4' }]}
          currentIndex={0}
          onNavigate={noop}
          playerColor={playerColor}
          opponentName="some_opponent"
        />,
      )
      expect(getByText('some_opponent')).toBeInTheDocument()
      expect(queryByText('Engine')).toBeNull()
    },
  )
})

describe('MoveList move evals', () => {
  it('shows the resulting eval for each move', () => {
    const evals = renderAndGetEvals([
      { san: 'e4', eval: 30 },
      { san: 'h5', eval: 160 },
    ])
    expect(evals[0]).toBe('+0.3')
    expect(evals[1]).toBe('+1.6')
  })

  it('shows a negative resulting eval', () => {
    const evals = renderAndGetEvals([
      { san: 'e4', eval: 100 },
      { san: 'e5', eval: 50 },
      { san: 'Qh5', eval: -100 },
    ])
    expect(evals[2]).toBe('\u22121')
  })

  it('shows 0 for an even position', () => {
    const evals = renderAndGetEvals([
      { san: 'e4', eval: 0 },
    ])
    expect(evals[0]).toBe('0')
  })

  it('shows nothing when eval is not available', () => {
    const evals = renderAndGetEvals([
      { san: 'e4' },
    ])
    expect(evals[0]).toBe('')
  })

  it('shows the resulting eval even when the previous eval is missing', () => {
    const evals = renderAndGetEvals([
      { san: 'e4' },
      { san: 'e5', eval: 50 },
    ])
    expect(evals[1]).toBe('+0.5')
  })
})

describe('MoveList header eval', () => {
  it('shows eval of selected move in the header', () => {
    const headerEval = renderAndGetHeaderEval(
      [
        { san: 'e4', eval: 30 },
        { san: 'e5', eval: 50 },
      ],
      0,
    )
    expect(headerEval).toBe('+0.3')
  })

  it('shows eval of last move when currentIndex is null', () => {
    const headerEval = renderAndGetHeaderEval(
      [
        { san: 'e4', eval: 30 },
        { san: 'e5', eval: 50 },
      ],
      null,
    )
    expect(headerEval).toBe('+0.5')
  })

  it('shows nothing when no eval is available', () => {
    const headerEval = renderAndGetHeaderEval(
      [{ san: 'e4' }],
      0,
    )
    expect(headerEval).toBe('')
  })
})

describe('MoveList auto-scroll', () => {
  it('scrolls to the top and clears move selection at the starting position', () => {
    const frames = installAnimationFrameQueue()
    const onNavigate = vi.fn()
    const { container, rerender } = render(
      <MoveList
        moves={GAME_MOVES}
        currentIndex={0}
        onNavigate={onNavigate}
      />,
    )

    const scrollContainer = container.querySelector('.move-list-scroll') as HTMLDivElement
    const { scrollTo, getScrollTop } = setMoveListScrollMetrics(scrollContainer, {
      containerTop: 100,
      clientHeight: 120,
      headerHeight: 32,
      initialScrollTop: 180,
    })

    frames.clear()
    const startButton = container.querySelector('[title="Go to starting position"]') as HTMLButtonElement
    fireEvent.click(startButton)
    expect(onNavigate).toHaveBeenCalledWith(-1)

    rerender(
      <MoveList
        moves={GAME_MOVES}
        currentIndex={-1}
        onNavigate={onNavigate}
      />,
    )

    frames.flushAll()

    expect(scrollTo).toHaveBeenCalledWith({ top: 0, behavior: 'auto' })
    expect(getScrollTop()).toBe(0)
    expect(container.querySelectorAll('.move-button.selected')).toHaveLength(0)
  })

  it('scrolls selected moves below the sticky header when they are clipped at the top', () => {
    const frames = installAnimationFrameQueue()
    const { container } = render(
      <MoveList
        moves={GAME_MOVES}
        currentIndex={0}
        onNavigate={noop}
      />,
    )

    const scrollContainer = container.querySelector('.move-list-scroll') as HTMLDivElement
    const { scrollTo, getScrollTop } = setMoveListScrollMetrics(scrollContainer, {
      containerTop: 100,
      clientHeight: 120,
      headerHeight: 32,
      initialScrollTop: 40,
    })
    const selectedMove = container.querySelector('.move-button.selected') as HTMLButtonElement
    mockTargetRect(selectedMove, {
      containerTop: 100,
      contentTop: 60,
      initialScrollTop: 40,
      height: 24,
    })

    frames.flushAll()

    expect(scrollTo).toHaveBeenCalledWith({ top: 28, behavior: 'auto' })
    expect(getScrollTop()).toBe(28)
  })

  it('auto-scrolls selected variation plies with the shared helper', () => {
    const frames = installAnimationFrameQueue()
    const varNode = makeNode({ id: 'v1', san: 'Nf6', parentGameIndex: 4 })
    const tree = makeTree([varNode], new Map([[4, ['v1']]]))

    const { container } = render(
      <MoveList
        moves={GAME_MOVES}
        currentIndex={4}
        onNavigate={noop}
        {...variationActiveProps(tree, 'v1')}
      />,
    )

    const scrollContainer = container.querySelector('.move-list-scroll') as HTMLDivElement
    const { scrollTo, getScrollTop } = setMoveListScrollMetrics(scrollContainer, {
      containerTop: 100,
      clientHeight: 120,
      headerHeight: 32,
      initialScrollTop: 0,
    })
    const selectedPly = container.querySelector('.variation-ply--selected') as HTMLElement
    mockTargetRect(selectedPly, {
      containerTop: 100,
      contentTop: 150,
      initialScrollTop: 0,
      height: 24,
    })

    frames.flushAll()

    // bottom-clip with a 2-row margin: targetBottom 174 + margin 48 - clientHeight 120
    expect(scrollTo).toHaveBeenCalledWith({ top: 102, behavior: 'auto' })
    expect(getScrollTop()).toBe(102)
  })

  it('auto-scrolls the latest message bubble with the shared helper', () => {
    const frames = installAnimationFrameQueue()
    const { container, rerender } = render(
      <MoveList
        moves={GAME_MOVES}
        currentIndex={0}
        onNavigate={noop}
      />,
    )

    frames.clear()
    const messages = new Map([
      [4, [{ key: 'msg1', variant: 'srs-pass' as const, text: 'Nice!' }]],
    ])

    rerender(
      <MoveList
        moves={GAME_MOVES}
        currentIndex={0}
        onNavigate={noop}
        messages={messages}
      />,
    )

    const scrollContainer = container.querySelector('.move-list-scroll') as HTMLDivElement
    const { scrollTo, getScrollTop } = setMoveListScrollMetrics(scrollContainer, {
      containerTop: 100,
      clientHeight: 120,
      headerHeight: 32,
      initialScrollTop: 20,
    })
    const lastMessage = container.querySelector('.move-bubble') as HTMLDivElement
    mockTargetRect(lastMessage, {
      containerTop: 100,
      contentTop: 160,
      initialScrollTop: 20,
      height: 30,
    })

    frames.flushAll()

    expect(scrollTo).toHaveBeenCalledWith({ top: 70, behavior: 'smooth' })
    expect(getScrollTop()).toBe(70)
  })

  it('keeps a 2-row margin below the selected move when room exists', () => {
    const frames = installAnimationFrameQueue()
    const { container } = render(
      <MoveList
        moves={GAME_MOVES}
        currentIndex={0}
        onNavigate={noop}
      />,
    )

    const scrollContainer = container.querySelector('.move-list-scroll') as HTMLDivElement
    const { scrollTo, getScrollTop } = setMoveListScrollMetrics(scrollContainer, {
      containerTop: 100,
      clientHeight: 200,
      headerHeight: 32,
      initialScrollTop: 0,
    })
    const selectedMove = container.querySelector('.move-button.selected') as HTMLButtonElement
    mockTargetRect(selectedMove, {
      containerTop: 100,
      contentTop: 190,
      initialScrollTop: 0,
      height: 24,
    })

    frames.flushAll()

    // bottom-clip: targetBottom 214 + margin (2*24=48) - clientHeight 200
    expect(scrollTo).toHaveBeenCalledWith({ top: 62, behavior: 'auto' })
    expect(getScrollTop()).toBe(62)
  })

  it('collapses the margin on a short viewport so the selection stays visible', () => {
    const frames = installAnimationFrameQueue()
    const { container } = render(
      <MoveList
        moves={GAME_MOVES}
        currentIndex={0}
        onNavigate={noop}
      />,
    )

    const scrollContainer = container.querySelector('.move-list-scroll') as HTMLDivElement
    const { scrollTo, getScrollTop } = setMoveListScrollMetrics(scrollContainer, {
      containerTop: 100,
      clientHeight: 68, // header 32 + ~1.5 rows
      headerHeight: 32,
      initialScrollTop: 0,
    })
    const selectedMove = container.querySelector('.move-button.selected') as HTMLButtonElement
    mockTargetRect(selectedMove, {
      containerTop: 100,
      contentTop: 50,
      initialScrollTop: 0,
      height: 24,
    })

    frames.flushAll()

    // desiredMargin 48 clamps to visibleHeight(36) - height(24) = 12.
    // targetBottom 74 + margin 12 - clientHeight 68 = 18.
    expect(scrollTo).toHaveBeenCalledWith({ top: 18, behavior: 'auto' })
    // After scrolling, the selected row's top (50) sits at the sticky inset (18 + 32).
    expect(getScrollTop()).toBe(18)
  })

  it('top-aligns an oversized selected move without applying the margin', () => {
    const frames = installAnimationFrameQueue()
    const { container } = render(
      <MoveList
        moves={GAME_MOVES}
        currentIndex={0}
        onNavigate={noop}
      />,
    )

    const scrollContainer = container.querySelector('.move-list-scroll') as HTMLDivElement
    const { scrollTo, getScrollTop } = setMoveListScrollMetrics(scrollContainer, {
      containerTop: 100,
      clientHeight: 120,
      headerHeight: 32,
      initialScrollTop: 0,
    })
    const selectedMove = container.querySelector('.move-button.selected') as HTMLButtonElement
    mockTargetRect(selectedMove, {
      containerTop: 100,
      contentTop: 50,
      initialScrollTop: 0,
      height: 100, // taller than visibleHeight (120 - 32 = 88)
    })

    frames.flushAll()

    // oversized target: top-align below the sticky inset (targetTop 50 - 32)
    expect(scrollTo).toHaveBeenCalledWith({ top: 18, behavior: 'auto' })
    expect(getScrollTop()).toBe(18)
  })
})

// ---------------------------------------------------------------------------
// Variation integration helpers
// ---------------------------------------------------------------------------

const GAME_MOVES = [
  { san: 'e4', eval: 30 },
  { san: 'e5', eval: 20 },
  { san: 'Nf3', eval: 40 },
  { san: 'Nc6', eval: 30 },
  { san: 'Bb5', eval: 50 },
  { san: 'a6', eval: 40 },
]

function makeNode(overrides: Partial<VarNode> & { id: string; san: string }): VarNode {
  return {
    fen: 'fen',
    fenBefore: 'fenBefore',
    uci: 'e2e4',
    parentId: null,
    parentGameIndex: 0,
    branchPlyOffset: 0,
    children: [],
    nestingLevel: 0,
    ...overrides,
  }
}

function makeTree(nodes: VarNode[], rootBranches: Map<number, VariationNodeId[]>): VariationTree {
  const nodeMap = new Map<VariationNodeId, VarNode>()
  for (const n of nodes) nodeMap.set(n.id, n)
  return { nodes: nodeMap, rootBranches }
}

function makeGetAbsolutePly(tree: VariationTree) {
  return (nodeId: VariationNodeId): number => {
    const node = tree.nodes.get(nodeId)
    if (!node) return 0
    let depth = 0
    let current: VarNode | undefined = node
    while (current?.parentId) {
      depth++
      current = tree.nodes.get(current.parentId)
    }
    return (current?.parentGameIndex ?? 0) + 1 + depth
  }
}

// Full variation prop set for isVariationActive
function variationActiveProps(
  tree: VariationTree,
  selectedId: VariationNodeId,
  overrides?: {
    onVarSelect?: (id: VariationNodeId | null) => void
    navigateUp?: (id: VariationNodeId) => NavigateUpResult | null
    navigateDown?: (id: VariationNodeId) => VariationNodeId | null
  },
) {
  return {
    variationTree: tree,
    selectedVarNodeId: selectedId,
    onVarSelect: overrides?.onVarSelect ?? vi.fn(),
    getAbsolutePly: makeGetAbsolutePly(tree),
    navigateUp: overrides?.navigateUp ?? vi.fn(() => null),
    navigateDown: overrides?.navigateDown ?? vi.fn(() => null),
  }
}

describe('MoveList focus during arrow navigation', () => {
  const MOVES = [{ san: 'e4' }, { san: 'e5' }, { san: 'Nf3' }, { san: 'Nc6' }]

  // Owns the selection, as the real parents do.
  const NavigableMoveList = ({ moves = MOVES }: { moves?: typeof MOVES }) => {
    const [index, setIndex] = useState<number | null>(null)
    return (
      <>
        <button type="button">Outside</button>
        <MoveList moves={moves} currentIndex={index} onNavigate={setIndex} />
      </>
    )
  }

  const move = (san: string) => screen.getByRole('button', { name: san })

  // user-event moves focus the way real clicks and key presses do.
  const setup = (ui = <NavigableMoveList />) => {
    const user = userEvent.setup()
    const frames = installAnimationFrameQueue()
    const view = render(ui)
    frames.flushAll()
    return {
      ...view,
      flushFrames: frames.flushAll,
      press: async (key: 'ArrowLeft' | 'ArrowRight') => {
        await user.keyboard(`{${key}}`)
        frames.flushAll()
      },
      click: async (element: Element) => {
        await user.click(element)
        frames.flushAll()
      },
    }
  }

  it('moves focus from the clicked move along with the selection, without scrolling', async () => {
    const { click, press } = setup()
    await click(move('e5'))
    const focus = vi.spyOn(HTMLElement.prototype, 'focus')

    await press('ArrowRight')
    expect(move('Nf3')).toHaveClass('selected')
    expect(move('Nf3')).toHaveFocus()
    await press('ArrowRight')
    expect(move('Nc6')).toHaveFocus()
    await press('ArrowLeft')
    expect(move('Nf3')).toHaveFocus()

    expect(focus).toHaveBeenCalledTimes(3)
    for (const [options] of focus.mock.calls) {
      expect(options).toEqual({ preventScroll: true })
    }
  })

  it('leaves no move focused at the starting position and picks focus up again after it', async () => {
    const { click, press } = setup()
    await click(move('e4'))

    await press('ArrowLeft')
    expect(move('e4')).not.toHaveClass('selected')
    expect(move('e4')).not.toHaveFocus()

    await press('ArrowRight')
    expect(move('e4')).toHaveClass('selected')
    expect(move('e4')).toHaveFocus()
  })

  // Focus on the list itself would make Tab restart from the first move.
  describe('clicking a variation move', () => {
    const NavigableWithVariation = () => {
      const [index, setIndex] = useState<number | null>(0)
      const tree = makeTree([makeNode({ id: 'v1', san: 'd5', parentGameIndex: 0 })], new Map([[0, ['v1']]]))
      return (
        <MoveList
          moves={MOVES}
          currentIndex={index}
          onNavigate={setIndex}
          variationTree={tree}
          getAbsolutePly={makeGetAbsolutePly(tree)}
          onVarSelect={noop}
        />
      )
    }

    it('does not focus the list', async () => {
      const { click } = setup(<NavigableWithVariation />)

      await click(screen.getByText('d5'))

      expect(document.body).toHaveFocus()
    })

    it('releases focus resting on the list at the starting position', async () => {
      const { click, press } = setup(<NavigableWithVariation />)
      await click(move('e4'))
      await press('ArrowLeft')
      expect(document.body).not.toHaveFocus()

      await click(screen.getByText('d5'))

      expect(document.body).toHaveFocus()
    })
  })

  it('does not focus the list on click after focus has rested there', async () => {
    const { click, press } = setup()
    await click(move('e4'))
    await press('ArrowLeft')
    await press('ArrowRight')

    await click(screen.getByText('Engine'))

    expect(document.body).toHaveFocus()
  })

  it('does not take focus from outside the list', async () => {
    const { click, press } = setup()
    const outside = screen.getByRole('button', { name: 'Outside' })
    await click(outside)

    await press('ArrowLeft')

    expect(move('Nf3')).toHaveClass('selected')
    expect(outside).toHaveFocus()
  })

  it('does not move focus when a new move arrives', () => {
    const { flushFrames, rerender } = setup()
    move('e5').focus()

    rerender(<NavigableMoveList moves={[...MOVES, { san: 'Bb5' }]} />)
    flushFrames()

    expect(move('Bb5')).toHaveClass('selected')
    expect(move('e5')).toHaveFocus()
  })
})

// ---------------------------------------------------------------------------
// Variation integration tests
// ---------------------------------------------------------------------------

describe('MoveList variation integration', () => {
  describe('branch anchoring parity', () => {
    it('branch at whiteIdx (even) renders after the pair, first ply is black', () => {
      // Branch at whiteIdx=4 (after white move Bb5) → variation starts with black ply
      const varNode = makeNode({
        id: 'v1',
        san: 'Nf6', // black response alternative
        parentGameIndex: 4,
      })
      const tree = makeTree([varNode], new Map([[4, ['v1']]]))

      const { container } = render(
        <MoveList
          moves={GAME_MOVES}
          currentIndex={0}
          onNavigate={noop}
          variationTree={tree}
          getAbsolutePly={makeGetAbsolutePly(tree)}
          onVarSelect={noop}
        />,
      )

      const variationLines = container.querySelectorAll('.variation-line')
      expect(variationLines.length).toBe(1)

      // Variation ply should contain a black move number (absPly=5, fullmove=3, isBlack)
      const moveNum = variationLines[0].querySelector('.variation-move-number')
      expect(moveNum?.textContent).toBe('3...')
    })

    it('branch at blackIdx (odd) renders after the pair, first ply is white', () => {
      // Branch at blackIdx=5 (after black move a6) → variation starts with white ply
      const varNode = makeNode({
        id: 'v1',
        san: 'Ba4', // white alternative
        parentGameIndex: 5,
      })
      const tree = makeTree([varNode], new Map([[5, ['v1']]]))

      const { container } = render(
        <MoveList
          moves={GAME_MOVES}
          currentIndex={0}
          onNavigate={noop}
          variationTree={tree}
          getAbsolutePly={makeGetAbsolutePly(tree)}
          onVarSelect={noop}
        />,
      )

      const variationLines = container.querySelectorAll('.variation-line')
      expect(variationLines.length).toBe(1)

      // absPly=6 → fullmove=4, isBlack=false → white format "4. "
      const moveNum = variationLines[0].querySelector('.variation-move-number')
      expect(moveNum?.textContent).toBe('4. ')
    })
  })

  it('starting-position branches render before the first pair', () => {
    const varNode = makeNode({
      id: 'v-start',
      san: 'd4',
      parentGameIndex: -1,
    })
    const tree = makeTree([varNode], new Map([[-1, ['v-start']]]))

    const { container } = render(
      <MoveList
        moves={GAME_MOVES}
        currentIndex={0}
        onNavigate={noop}
        variationTree={tree}
        getAbsolutePly={makeGetAbsolutePly(tree)}
        onVarSelect={noop}
      />,
    )

    const grid = container.querySelector('.move-list-grid')!
    const children = Array.from(grid.children)
    // First 3 children are headers, then variation line should come before any MoveRow
    // Find first variation-line and first move-number
    const firstVarLine = children.findIndex(el => el.classList.contains('variation-line'))
    const firstMoveNumber = children.findIndex(el => el.classList.contains('move-number'))
    expect(firstVarLine).toBeLessThan(firstMoveNumber)
  })

  it('multiple branches from same point render in rootBranches array order', () => {
    const v1 = makeNode({ id: 'v1', san: 'Nf6', parentGameIndex: 4 })
    const v2 = makeNode({ id: 'v2', san: 'Be7', parentGameIndex: 4 })
    const tree = makeTree([v1, v2], new Map([[4, ['v1', 'v2']]]))

    const { container } = render(
      <MoveList
        moves={GAME_MOVES}
        currentIndex={0}
        onNavigate={noop}
        variationTree={tree}
        getAbsolutePly={makeGetAbsolutePly(tree)}
        onVarSelect={noop}
      />,
    )

    const variationLines = container.querySelectorAll('.variation-line')
    expect(variationLines.length).toBe(2)
    expect(variationLines[0].textContent).toContain('Nf6')
    expect(variationLines[1].textContent).toContain('Be7')
  })

  it('bubble messages and variation branches coexist', () => {
    const varNode = makeNode({ id: 'v1', san: 'Nf6', parentGameIndex: 4 })
    const tree = makeTree([varNode], new Map([[4, ['v1']]]))

    const messages = new Map([
      [4, [{ key: 'msg1', variant: 'srs-pass' as const, text: 'Nice!' }]],
    ])

    const { container } = render(
      <MoveList
        moves={GAME_MOVES}
        currentIndex={4}
        onNavigate={noop}
        variationTree={tree}
        getAbsolutePly={makeGetAbsolutePly(tree)}
        onVarSelect={noop}
        messages={messages}
      />,
    )

    // Both bubble and variation should render
    const bubbles = container.querySelectorAll('.move-bubble')
    const variationLines = container.querySelectorAll('.variation-line')
    expect(bubbles.length).toBeGreaterThan(0)
    expect(variationLines.length).toBe(1)
  })

  describe('selection suppression', () => {
    it('no MoveRow has .selected when isVariationActive', () => {
      const varNode = makeNode({ id: 'v1', san: 'Nf6', parentGameIndex: 4 })
      const tree = makeTree([varNode], new Map([[4, ['v1']]]))

      const { container } = render(
        <MoveList
          moves={GAME_MOVES}
          currentIndex={2}
          onNavigate={noop}
          {...variationActiveProps(tree, 'v1')}
        />,
      )

      const selectedButtons = container.querySelectorAll('.move-button.selected')
      expect(selectedButtons.length).toBe(0)
    })

    it('MoveRows keep .selected when selectedVarNodeId set but callbacks missing', () => {
      const varNode = makeNode({ id: 'v1', san: 'Nf6', parentGameIndex: 4 })
      const tree = makeTree([varNode], new Map([[4, ['v1']]]))

      const { container } = render(
        <MoveList
          moves={GAME_MOVES}
          currentIndex={2}
          onNavigate={noop}
          variationTree={tree}
          selectedVarNodeId="v1"
          getAbsolutePly={makeGetAbsolutePly(tree)}
          // Missing onVarSelect, navigateUp, navigateDown → not isVariationActive
        />,
      )

      const selectedButtons = container.querySelectorAll('.move-button.selected')
      expect(selectedButtons.length).toBeGreaterThan(0)
    })
  })

  describe('header eval override', () => {
    it('shows headerEvalOverride when isVariationActive', () => {
      const varNode = makeNode({ id: 'v1', san: 'Nf6', parentGameIndex: 4 })
      const tree = makeTree([varNode], new Map([[4, ['v1']]]))

      const { container } = render(
        <MoveList
          moves={GAME_MOVES}
          currentIndex={2}
          onNavigate={noop}
          {...variationActiveProps(tree, 'v1')}
          headerEvalOverride="+2.5"
        />,
      )

      const header = container.querySelector('.move-list-header-eval')
      expect(header?.textContent).toBe('+2.5')
    })

    it('shows empty header when isVariationActive and no override provided', () => {
      const varNode = makeNode({ id: 'v1', san: 'Nf6', parentGameIndex: 4 })
      const tree = makeTree([varNode], new Map([[4, ['v1']]]))

      const { container } = render(
        <MoveList
          moves={GAME_MOVES}
          currentIndex={2}
          onNavigate={noop}
          {...variationActiveProps(tree, 'v1')}
        />,
      )

      const header = container.querySelector('.move-list-header-eval')
      expect(header?.textContent).toBe('')
    })

    it('shows main-line eval when selectedVarNodeId set but not isVariationActive', () => {
      const varNode = makeNode({ id: 'v1', san: 'Nf6', parentGameIndex: 4 })
      const tree = makeTree([varNode], new Map([[4, ['v1']]]))

      const { container } = render(
        <MoveList
          moves={GAME_MOVES}
          currentIndex={2}
          onNavigate={noop}
          variationTree={tree}
          selectedVarNodeId="v1"
          getAbsolutePly={makeGetAbsolutePly(tree)}
          headerEvalOverride="+2.5"
        />,
      )

      // Should show main-line eval for Nf3 (index 2, eval=40) not the override
      const header = container.querySelector('.move-list-header-eval')
      expect(header?.textContent).toBe('+0.4')
    })
  })

  describe('button navigation', () => {
    it('Prev button calls navigateUp when isVariationActive', () => {
      const varNode = makeNode({ id: 'v1', san: 'Nf6', parentGameIndex: 4 })
      const tree = makeTree([varNode], new Map([[4, ['v1']]]))
      const onVarSelect = vi.fn()
      const onNavigate = vi.fn()
      const navigateUp = vi.fn(() => ({ type: 'game' as const, moveIndex: 4 }))

      const { container } = render(
        <MoveList
          moves={GAME_MOVES}
          currentIndex={4}
          onNavigate={onNavigate}
          {...variationActiveProps(tree, 'v1', { onVarSelect, navigateUp })}
        />,
      )

      const prevBtn = container.querySelector('[title="Previous move (←)"]') as HTMLButtonElement
      prevBtn.click()

      expect(navigateUp).toHaveBeenCalledWith('v1')
      expect(onVarSelect).toHaveBeenCalledWith(null)
      expect(onNavigate).toHaveBeenCalledWith(4)
    })

    it('Next button calls navigateDown when isVariationActive', () => {
      const v1 = makeNode({ id: 'v1', san: 'Nf6', parentGameIndex: 4, children: ['v2'] })
      const v2 = makeNode({ id: 'v2', san: 'Bc4', parentId: 'v1', parentGameIndex: 4, branchPlyOffset: 1 })
      const tree = makeTree([v1, v2], new Map([[4, ['v1']]]))
      const onVarSelect = vi.fn()
      const navigateDown = vi.fn(() => 'v2')

      const { container } = render(
        <MoveList
          moves={GAME_MOVES}
          currentIndex={4}
          onNavigate={noop}
          {...variationActiveProps(tree, 'v1', { onVarSelect, navigateDown })}
        />,
      )

      const nextBtn = container.querySelector('[title="Next move (→)"]') as HTMLButtonElement
      nextBtn.click()

      expect(navigateDown).toHaveBeenCalledWith('v1')
      expect(onVarSelect).toHaveBeenCalledWith('v2')
    })

    it('Next button is disabled at variation dead end', () => {
      const varNode = makeNode({ id: 'v1', san: 'Nf6', parentGameIndex: 4 })
      const tree = makeTree([varNode], new Map([[4, ['v1']]]))

      const { container } = render(
        <MoveList
          moves={GAME_MOVES}
          currentIndex={4}
          onNavigate={noop}
          {...variationActiveProps(tree, 'v1')}
        />,
      )

      const nextBtn = container.querySelector('[title="Next move (→)"]') as HTMLButtonElement
      expect(nextBtn.disabled).toBe(true)
    })

    it('buttons use main-line logic when selectedVarNodeId set but callbacks missing', () => {
      const varNode = makeNode({ id: 'v1', san: 'Nf6', parentGameIndex: 4 })
      const tree = makeTree([varNode], new Map([[4, ['v1']]]))

      const { container } = render(
        <MoveList
          moves={GAME_MOVES}
          currentIndex={2}
          onNavigate={noop}
          variationTree={tree}
          selectedVarNodeId="v1"
          getAbsolutePly={makeGetAbsolutePly(tree)}
          // Missing callbacks → not isVariationActive
        />,
      )

      // Next button should be enabled (main-line: index 2, can go to 3)
      const nextBtn = container.querySelector('[title="Next move (→)"]') as HTMLButtonElement
      expect(nextBtn.disabled).toBe(false)
    })
  })

  describe('keyboard navigation', () => {
    it('ArrowLeft on first variation ply returns to parent game move', () => {
      const varNode = makeNode({ id: 'v1', san: 'Nf6', parentGameIndex: 4 })
      const tree = makeTree([varNode], new Map([[4, ['v1']]]))
      const onVarSelect = vi.fn()
      const onNavigate = vi.fn()
      const navigateUp = vi.fn(() => ({ type: 'game' as const, moveIndex: 4 }))

      render(
        <MoveList
          moves={GAME_MOVES}
          currentIndex={4}
          onNavigate={onNavigate}
          {...variationActiveProps(tree, 'v1', { onVarSelect, navigateUp })}
        />,
      )

      fireEvent.keyDown(window, { key: 'ArrowLeft' })

      expect(navigateUp).toHaveBeenCalledWith('v1')
      expect(onVarSelect).toHaveBeenCalledWith(null)
      expect(onNavigate).toHaveBeenCalledWith(4)
    })

    it('ArrowRight at variation dead end does nothing', () => {
      const varNode = makeNode({ id: 'v1', san: 'Nf6', parentGameIndex: 4 })
      const tree = makeTree([varNode], new Map([[4, ['v1']]]))
      const onVarSelect = vi.fn()
      const onNavigate = vi.fn()
      const navigateDown = vi.fn(() => null) // dead end

      render(
        <MoveList
          moves={GAME_MOVES}
          currentIndex={4}
          onNavigate={onNavigate}
          {...variationActiveProps(tree, 'v1', { onVarSelect, navigateDown })}
        />,
      )

      fireEvent.keyDown(window, { key: 'ArrowRight' })

      expect(navigateDown).toHaveBeenCalledWith('v1')
      expect(onVarSelect).not.toHaveBeenCalled()
      expect(onNavigate).not.toHaveBeenCalled()
    })

    it('ArrowRight on main-line move does not enter a variation', () => {
      const varNode = makeNode({ id: 'v1', san: 'Nf6', parentGameIndex: 2 })
      const tree = makeTree([varNode], new Map([[2, ['v1']]]))
      const onNavigate = vi.fn()

      render(
        <MoveList
          moves={GAME_MOVES}
          currentIndex={2}
          onNavigate={onNavigate}
          variationTree={tree}
          getAbsolutePly={makeGetAbsolutePly(tree)}
          onVarSelect={noop}
          // Not isVariationActive (selectedVarNodeId not set)
        />,
      )

      fireEvent.keyDown(window, { key: 'ArrowRight' })

      // Should advance to next main-line move, not enter variation
      expect(onNavigate).toHaveBeenCalledWith(3)
    })

    it('does not handle window arrow keys when keyboard navigation is suppressed', () => {
      const onNavigate = vi.fn()

      render(
        <MoveList
          moves={GAME_MOVES}
          currentIndex={2}
          onNavigate={onNavigate}
          suppressKeyboardNavigation
        />,
      )

      fireEvent.keyDown(window, { key: 'ArrowRight' })
      fireEvent.keyDown(window, { key: 'ArrowLeft' })

      expect(onNavigate).not.toHaveBeenCalled()
    })

    it('handles window arrow keys when keyboard navigation is not suppressed', () => {
      const onNavigate = vi.fn()

      render(
        <MoveList
          moves={GAME_MOVES}
          currentIndex={2}
          onNavigate={onNavigate}
        />,
      )

      fireEvent.keyDown(window, { key: 'ArrowRight' })

      expect(onNavigate).toHaveBeenCalledWith(3)
    })
  })

  it('starting-position variation renders when moves array is empty', () => {
    const varNode = makeNode({
      id: 'v-start',
      san: 'd4',
      parentGameIndex: -1,
    })
    const tree = makeTree([varNode], new Map([[-1, ['v-start']]]))

    const { container } = render(
      <MoveList
        moves={[]}
        currentIndex={null}
        onNavigate={noop}
        variationTree={tree}
        getAbsolutePly={makeGetAbsolutePly(tree)}
        onVarSelect={noop}
      />,
    )

    // Should render the grid with variation, not "No moves yet"
    expect(container.querySelector('.move-list-empty')).toBeNull()
    const variationLines = container.querySelectorAll('.variation-line')
    expect(variationLines.length).toBe(1)
    expect(variationLines[0].textContent).toContain('d4')
  })

  it('no variation ply is highlighted when selectedVarNodeId set but not isVariationActive', () => {
    const varNode = makeNode({ id: 'v1', san: 'Nf6', parentGameIndex: 4 })
    const tree = makeTree([varNode], new Map([[4, ['v1']]]))

    const { container } = render(
      <MoveList
        moves={GAME_MOVES}
        currentIndex={2}
        onNavigate={noop}
        variationTree={tree}
        selectedVarNodeId="v1"
        getAbsolutePly={makeGetAbsolutePly(tree)}
        // Missing onVarSelect, navigateUp, navigateDown → not isVariationActive
      />,
    )

    // No variation ply should be highlighted
    expect(container.querySelector('.variation-ply--selected')).toBeNull()
    // Main-line selection should still work
    expect(container.querySelectorAll('.move-button.selected').length).toBeGreaterThan(0)
  })

  describe('whiteIdx branch split layout', () => {
    it('variation line appears between white and black cells for whiteIdx branch', () => {
      // Branch at whiteIdx=4 → split row: white cell, dots, variation, then black cell
      const varNode = makeNode({ id: 'v1', san: 'Nf6', parentGameIndex: 4 })
      const tree = makeTree([varNode], new Map([[4, ['v1']]]))

      const { container } = render(
        <MoveList
          moves={GAME_MOVES}
          currentIndex={0}
          onNavigate={noop}
          variationTree={tree}
          getAbsolutePly={makeGetAbsolutePly(tree)}
          onVarSelect={noop}
        />,
      )

      const grid = container.querySelector('.move-list-grid')!
      const children = Array.from(grid.children)

      // Find the variation line, and the move buttons for white (Bb5, idx=4) and black (a6, idx=5)
      const varLineIdx = children.findIndex(el => el.classList.contains('variation-line'))
      const allButtons = children.filter(el => el.classList.contains('move-button'))
      // Bb5 is the 5th move button (0-indexed: e4, e5, Nf3, Nc6, Bb5)
      const whiteBtnIdx = children.indexOf(allButtons[4])
      // a6 is the 6th move button (after the split, in black-only row)
      const blackBtnIdx = children.indexOf(allButtons[5])

      expect(varLineIdx).toBeGreaterThan(whiteBtnIdx)
      expect(varLineIdx).toBeLessThan(blackBtnIdx)
    })

    it('whiteIdx branch shows placeholder dots after white cell', () => {
      const varNode = makeNode({ id: 'v1', san: 'Nf6', parentGameIndex: 4 })
      const tree = makeTree([varNode], new Map([[4, ['v1']]]))

      const { container } = render(
        <MoveList
          moves={GAME_MOVES}
          currentIndex={0}
          onNavigate={noop}
          variationTree={tree}
          getAbsolutePly={makeGetAbsolutePly(tree)}
          onVarSelect={noop}
        />,
      )

      const dots = container.querySelectorAll('.move-placeholder-dots')
      expect(dots.length).toBeGreaterThan(0)
    })

    it('same pair with both whiteIdx and blackIdx branches orders correctly', () => {
      // whiteIdx=4 branch (black-first var) and blackIdx=5 branch (white-first var)
      const v1 = makeNode({ id: 'v1', san: 'Nf6', parentGameIndex: 4 })
      const v2 = makeNode({ id: 'v2', san: 'Ba4', parentGameIndex: 5 })
      const tree = makeTree([v1, v2], new Map([[4, ['v1']], [5, ['v2']]]))

      const { container } = render(
        <MoveList
          moves={GAME_MOVES}
          currentIndex={0}
          onNavigate={noop}
          variationTree={tree}
          getAbsolutePly={makeGetAbsolutePly(tree)}
          onVarSelect={noop}
        />,
      )

      const grid = container.querySelector('.move-list-grid')!
      const children = Array.from(grid.children)
      const varLines = children.filter(el => el.classList.contains('variation-line'))

      // Should have 2 variation lines
      expect(varLines.length).toBe(2)

      // v1 (whiteIdx branch, Nf6) should come before v2 (blackIdx branch, Ba4)
      const v1Idx = children.indexOf(varLines[0])
      const v2Idx = children.indexOf(varLines[1])
      expect(varLines[0].textContent).toContain('Nf6')
      expect(varLines[1].textContent).toContain('Ba4')
      expect(v1Idx).toBeLessThan(v2Idx)

      // Black cell (a6) should be between the two variation lines
      const allButtons = children.filter(el => el.classList.contains('move-button'))
      const blackBtnIdx = children.indexOf(allButtons[5]) // a6
      expect(blackBtnIdx).toBeGreaterThan(v1Idx)
      expect(blackBtnIdx).toBeLessThan(v2Idx)
    })

    it('no trailing black-only row when branching from final white move with no black', () => {
      // 7 moves: last pair has white only (no black)
      const moves = [
        ...GAME_MOVES,
        { san: 'Re1', eval: 60 },
      ]
      // Branch at whiteIdx=6 (Re1, the final white-only move)
      const varNode = makeNode({ id: 'v1', san: 'Nf6', parentGameIndex: 6 })
      const tree = makeTree([varNode], new Map([[6, ['v1']]]))

      const { container } = render(
        <MoveList
          moves={moves}
          currentIndex={0}
          onNavigate={noop}
          variationTree={tree}
          getAbsolutePly={makeGetAbsolutePly(tree)}
          onVarSelect={noop}
        />,
      )

      // Should have variation line but no empty placeholder row after it
      const grid = container.querySelector('.move-list-grid')!
      const children = Array.from(grid.children)
      const varLineIdx = children.findIndex(el => el.classList.contains('variation-line'))
      expect(varLineIdx).toBeGreaterThan(-1)

      // After the variation line, there should be no move-button-placeholder pair
      // (i.e., no black-only split row with empty cells)
      const afterVar = children.slice(varLineIdx + 1)
      // There should be 0 trailing placeholders from a black-only row
      // (Other pairs may have placeholders, but we just check no empty row right after the var line)
      const firstAfterVar = afterVar[0]
      // The first element after the variation line should NOT be an empty move-number span
      // that would indicate a black-only split row
      if (firstAfterVar) {
        const isEmptyMoveNumber = firstAfterVar.classList.contains('move-number') && !firstAfterVar.textContent
        expect(isEmptyMoveNumber).toBe(false)
      }
    })

    it('click on split black cell fires onNavigate with correct index', () => {
      // Branch at whiteIdx=2 (Nf3) so black cell Nc6 (blackIdx=3) is in split row
      // Nc6 is NOT the last move, so onNavigate gets the raw index (not null)
      const varNode = makeNode({ id: 'v1', san: 'Bc5', parentGameIndex: 2 })
      const tree = makeTree([varNode], new Map([[2, ['v1']]]))
      const onNavigate = vi.fn()

      const { container } = render(
        <MoveList
          moves={GAME_MOVES}
          currentIndex={0}
          onNavigate={onNavigate}
          variationTree={tree}
          getAbsolutePly={makeGetAbsolutePly(tree)}
          onVarSelect={noop}
        />,
      )

      // Find the black cell for Nc6 (blackIdx=3) — it's in the split black-only row
      const allButtons = container.querySelectorAll('.move-button')
      // Nc6 is the 4th button (index 3)
      const blackBtn = allButtons[3] as HTMLButtonElement
      expect(blackBtn.textContent).toContain('Nc6')
      blackBtn.click()

      expect(onNavigate).toHaveBeenCalledWith(3)
    })
  })

  it('bubble messages and whiteIdx variation coexist with correct split layout', () => {
    const varNode = makeNode({ id: 'v1', san: 'Nf6', parentGameIndex: 4 })
    const tree = makeTree([varNode], new Map([[4, ['v1']]]))

    // Bubble on white move at index 4 (Bb5)
    const messages = new Map([
      [4, [{ key: 'msg1', variant: 'srs-pass' as const, text: 'Nice!' }]],
    ])

    const { container } = render(
      <MoveList
        moves={GAME_MOVES}
        currentIndex={4}
        onNavigate={noop}
        variationTree={tree}
        getAbsolutePly={makeGetAbsolutePly(tree)}
        onVarSelect={noop}
        messages={messages}
      />,
    )

    const grid = container.querySelector('.move-list-grid')!
    const children = Array.from(grid.children)

    // All three should render
    const bubbles = container.querySelectorAll('.move-bubble')
    const variationLines = container.querySelectorAll('.variation-line')
    expect(bubbles.length).toBeGreaterThan(0)
    expect(variationLines.length).toBe(1)

    // Order: bubble before variation, variation before black cell
    const bubbleIdx = children.findIndex(el => el.classList.contains('move-bubble'))
    const varLineIdx = children.findIndex(el => el.classList.contains('variation-line'))
    const allButtons = children.filter(el => el.classList.contains('move-button'))
    const blackBtnIdx = children.indexOf(allButtons[5]) // a6
    expect(bubbleIdx).toBeLessThan(varLineIdx)
    expect(varLineIdx).toBeLessThan(blackBtnIdx)
  })

  it('renders variation lines without crashing when getAbsolutePly is missing', () => {
    const varNode = makeNode({ id: 'v1', san: 'Nf6', parentGameIndex: 4 })
    const tree = makeTree([varNode], new Map([[4, ['v1']]]))

    // No getAbsolutePly provided — should not crash, just skip variation rendering
    const { container } = render(
      <MoveList
        moves={GAME_MOVES}
        currentIndex={2}
        onNavigate={noop}
        variationTree={tree}
      />,
    )

    // Variation lines should not render (missing getAbsolutePly)
    expect(container.querySelectorAll('.variation-line').length).toBe(0)
    // But MoveRows should still render
    expect(container.querySelectorAll('.move-button').length).toBeGreaterThan(0)
  })
})

describe('MoveList — header eval mate codes', () => {
  it('shows a mate code in the main-line header', () => {
    const { container } = render(
      <MoveList
        moves={[
          { san: 'e4', eval: 30 },
          { san: 'e5', eval: null, evalMate: -2 },
        ]}
        currentIndex={1}
        onNavigate={noop}
      />,
    )
    const header = container.querySelector('.move-list-header-eval')
    expect(header?.textContent).toBe('−M2')
  })

  it('shows "#" in the main-line header at checkmate', () => {
    const { container } = render(
      <MoveList
        moves={[
          { san: 'e4', eval: 30 },
          { san: 'Qh4#', eval: null, evalMate: 0 },
        ]}
        currentIndex={1}
        onNavigate={noop}
      />,
    )
    const header = container.querySelector('.move-list-header-eval')
    expect(header?.textContent).toBe('#')
  })
})

describe('MoveList return-to-live emphasis (g-1y68 A2)', () => {
  const twoMoves = [
    { san: 'e4', eval: 30 },
    { san: 'e5', eval: 20 },
  ]

  it('emphasizes the ⟩⟩ button with a LIVE label while reviewing a live game', () => {
    const { container, getByText } = render(
      <MoveList
        moves={twoMoves}
        currentIndex={0}
        onNavigate={noop}
        isGameActive
      />,
    )
    expect(
      container.querySelector('.move-nav-button--return-live'),
    ).not.toBeNull()
    expect(getByText('LIVE')).toBeInTheDocument()
  })

  it('does not emphasize when already at the latest move', () => {
    const { container, queryByText } = render(
      <MoveList
        moves={twoMoves}
        currentIndex={null}
        onNavigate={noop}
        isGameActive
      />,
    )
    expect(container.querySelector('.move-nav-button--return-live')).toBeNull()
    expect(queryByText('LIVE')).toBeNull()
  })

  it('does not emphasize when the game is over', () => {
    const { container } = render(
      <MoveList
        moves={twoMoves}
        currentIndex={0}
        onNavigate={noop}
        isGameActive={false}
      />,
    )
    expect(container.querySelector('.move-nav-button--return-live')).toBeNull()
  })

  it('still returns to the latest move when the emphasized button is clicked', () => {
    const onNavigate = vi.fn()
    const { container } = render(
      <MoveList
        moves={twoMoves}
        currentIndex={0}
        onNavigate={onNavigate}
        isGameActive
      />,
    )
    const button = container.querySelector(
      '.move-nav-button--return-live',
    ) as HTMLButtonElement
    expect(button).not.toBeNull()
    fireEvent.click(button)
    expect(onNavigate).toHaveBeenCalledWith(null)
  })
})

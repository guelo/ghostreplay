import { memo, useEffect, useId, useMemo, useRef } from "react";
import type { ReactNode } from "react";
import { useMediaQuery } from "../../../hooks/useMediaQuery";
import type { DrillReview, ReplyTreeView } from "../../../stores/drillReviewStore";
import { GAME_COMPACT_QUERY } from "../../../styles/breakpoints";
import type {
  DrillReplyTree as ReplyTree,
  DrillTreeGroup,
  DrillTreeReply,
} from "../../../utils/api";
import { progressStatus } from "../domain/drillRecap";
import {
  EMPTY_TREE_TEXT,
  groupsAfter,
  indexReplyTree,
  onlyMoveStretch,
  practiceGapText,
  replyPath,
  stepMoves,
  stretchMoves,
} from "../domain/replyTree";
import "./DrillReplyTree.css";

type DrillReplyTreeProps = {
  /** Shown until the replies arrive, and when they do not. */
  openingName: string;
  tree: DrillReview["tree"];
  view: ReplyTreeView;
  /** Why the last drill picked here could not start. */
  errorMessage: string | null;
  /** The move the current focus ends on. Null without one. */
  focusMove: string | null;
  hasFocus: boolean;
  exhaustedFocusFens: readonly string[];
  /** A drill is starting or ending. Browsing stays possible. */
  disabled: boolean;
  onViewChange: (patch: Partial<ReplyTreeView>) => void;
  onRefresh: () => void;
  onBackToMoves: () => void;
  onBackToOpening: () => void;
  onDrillReply: (reply: DrillTreeReply) => void;
  onExplore: (reply: DrillTreeReply) => void;
};

/** Deeper rows stop moving right here, so a deep line stays readable in a 180px column. */
const MAX_INDENT = 3;

const count = (group: DrillTreeGroup) => (
  <span className="reply-tree__count">{`${group.cleared}/${group.total} cleared`}</span>
);

const Chevron = ({ isOpen }: { isOpen: boolean }) => (
  <span
    className={`reply-tree__chevron${isOpen ? " reply-tree__chevron--open" : ""}`}
    aria-hidden="true"
  />
);

const ReplyStatus = ({ reply }: { reply: DrillTreeReply }) => {
  const status = progressStatus(reply.progress);
  return (
    <span className="reply-tree__status">
      {status.accomplishment && (
        <span
          className={`reply-tree__done${status.isCleared ? " reply-tree__done--cleared" : ""}`}
        >
          {status.isCleared && <span aria-hidden="true">✓ </span>}
          {status.accomplishment}
        </span>
      )}{" "}
      {status.times && <span className="reply-tree__times">{status.times}</span>}{" "}
      {status.isMissed && (
        <span className="reply-tree__missed">Missed last time</span>
      )}
    </span>
  );
};

/** The two ways to practice a reply. Nothing starts without one of the buttons here. */
const ReplyDetail = ({
  reply,
  openingName,
  focusMove,
  hasFocus,
  isPreviewing,
  isExhausted,
  disabled,
  onPreview,
  onBackToOpening,
  onDrillReply,
  onExplore,
}: {
  reply: DrillTreeReply;
  openingName: string;
  isPreviewing: boolean;
  isExhausted: boolean;
  onPreview: (isPreviewing: boolean) => void;
} & Pick<
  DrillReplyTreeProps,
  | "focusMove"
  | "hasFocus"
  | "disabled"
  | "onBackToOpening"
  | "onDrillReply"
  | "onExplore"
>) => {
  const previewRef = useRef<HTMLDivElement>(null);
  const openerRef = useRef<HTMLButtonElement>(null);
  const wasPreviewingRef = useRef(isPreviewing);
  // Focus follows the preview in and out. Not onto Start: a held Enter key would press it.
  useEffect(() => {
    if (wasPreviewingRef.current === isPreviewing) return;
    wasPreviewingRef.current = isPreviewing;
    (isPreviewing ? previewRef : openerRef).current?.focus();
  }, [isPreviewing]);

  const back = (
    <button type="button" className="chess-button" onClick={onBackToOpening}>
      {`Back to ${openingName}`}
    </button>
  );
  return (
    <div className="reply-tree__detail">
      {isPreviewing ? (
        <div
          className="reply-tree__preview"
          role="group"
          aria-label={`Drill ${reply.san}`}
          ref={previewRef}
          tabIndex={-1}
        >
          <p>
            From {openingName}: <strong>{reply.preview}</strong>
          </p>
          {hasFocus && !reply.within_focus && (
            <p>
              {`This is outside your focus${focusMove ? ` on ${focusMove}` : ""}. Starting it ends the focus.`}
            </p>
          )}
          <div className="reply-tree__actions">
            <button
              type="button"
              className="chess-button primary"
              onClick={() => onDrillReply(reply)}
              disabled={disabled}
            >
              Start
            </button>
            <button
              type="button"
              className="chess-button"
              onClick={() => onPreview(false)}
              disabled={disabled}
            >
              Cancel
            </button>
          </div>
        </div>
      ) : (
        <>
          <div className="reply-tree__actions">
            <button
              type="button"
              className="chess-button primary"
              onClick={() => onPreview(true)}
              disabled={disabled}
              ref={openerRef}
            >
              Drill this reply
            </button>
            {reply.focus_option && (
              <button
                type="button"
                className="chess-button"
                onClick={() => onExplore(reply)}
                disabled={disabled || isExhausted}
              >
                {`Explore deeper from ${reply.san}`}
              </button>
            )}
          </div>
          {(!reply.focus_option || isExhausted) && (
            <>
              <p>
                {isExhausted
                  ? `The opening book has no replies below ${reply.san}.`
                  : practiceGapText(reply)}
              </p>
              {back}
            </>
          )}
        </>
      )}
    </div>
  );
};

/**
 * The opponent's replies below the chosen opening, and what the player has achieved on
 * each. Browsing changes nothing but this view.
 *
 * Wide screens show the whole path at once. Narrow ones show one decision at a time, with
 * the way there above it.
 */
const ReplyTreeBody = ({
  tree,
  view,
  onViewChange,
  exhaustedFocusFens,
  ...actions
}: Omit<DrillReplyTreeProps, "tree"> & { tree: ReplyTree }) => {
  const isStepped = useMediaQuery(GAME_COMPACT_QUERY);
  const index = useMemo(() => indexReplyTree(tree), [tree]);
  const baseId = useId();
  const stepRef = useRef<HTMLDivElement>(null);

  const selectedPath = useMemo(
    () => replyPath(index, view.selectedReplyId),
    [index, view.selectedReplyId],
  );
  // Open by default: the way to the last decision played, and the way to every reply
  // selected so far. With only the current one, closing it would fold the list around it.
  const { openReplyIds, openGroupIds } = useMemo(() => {
    const visited = view.visitedReplyIds.map((id) => replyPath(index, id));
    return {
      openReplyIds: new Set(
        [
          ...replyPath(index, index.playedPlace),
          ...visited.flatMap((path) => path.slice(0, -1)),
        ].map((reply) => reply.id),
      ),
      openGroupIds: new Set([
        ...index.playedGroupIds,
        ...visited.flat().map((reply) => index.groupOf.get(reply.id)!.id),
      ]),
    };
  }, [index, view.visitedReplyIds]);
  const isOpen = (id: string, byDefault: boolean) => view.toggled[id] ?? byDefault;
  const toggle = (id: string, isNowOpen: boolean) =>
    onViewChange({ toggled: { ...view.toggled, [id]: !isNowOpen } });

  const requestedPlace =
    view.place === undefined
      ? selectedPath.length > 0
        ? (selectedPath.at(-2)?.id ?? null)
        : index.playedPlace
      : view.place;
  // A refresh can take the place away.
  const place =
    requestedPlace !== null && index.replies.has(requestedPlace)
      ? requestedPlace
      : null;
  const goTo = (nextPlace: string | null) => {
    onViewChange({ place: nextPlace });
    stepRef.current?.focus();
  };

  const renderReply = (
    reply: DrillTreeReply,
    depth: number,
    stretch: ReadonlySet<string>,
  ): ReactNode => {
    const after = groupsAfter(index, reply);
    const isExpanded =
      !isStepped &&
      isOpen(
        reply.id,
        openReplyIds.has(reply.id) || after.some((group) => stretch.has(group.id)),
      );
    const isSelected = view.selectedReplyId === reply.id;
    const childrenId = `${baseId}-${reply.id}`;
    return (
      <li key={reply.id} className="reply-tree__reply">
        <div
          className={`reply-tree__row${isSelected ? " reply-tree__row--selected" : ""}`}
        >
          <button
            type="button"
            className="reply-tree__select"
            aria-expanded={isSelected}
            onClick={() =>
              onViewChange({
                selectedReplyId: isSelected ? null : reply.id,
                visitedReplyIds: [...new Set([...view.visitedReplyIds, reply.id])],
                isPreviewing: false,
                // Without a place of its own, a narrow screen goes where the selection
                // is. Good after a change of width, but not under the player's finger.
                place: isStepped ? place : undefined,
              })
            }
          >
            <span className="reply-tree__move">{reply.san}</span>{" "}
            <ReplyStatus reply={reply} />
          </button>
          {after.length > 0 && (
            <button
              type="button"
              className="reply-tree__deeper"
              aria-label={`Replies after ${reply.san}`}
              aria-expanded={isStepped ? undefined : isExpanded}
              aria-controls={isExpanded ? childrenId : undefined}
              onClick={() =>
                isStepped ? goTo(reply.id) : toggle(reply.id, isExpanded)
              }
            >
              <Chevron isOpen={isExpanded} />
            </button>
          )}
        </div>
        {reply.children_truncated && (
          <p className="reply-tree__omitted">
            {`Some replies after ${reply.san} aren't shown.`}
          </p>
        )}
        {isSelected && (
          <ReplyDetail
            {...actions}
            openingName={tree.anchor.opening_name}
            reply={reply}
            isPreviewing={view.isPreviewing}
            isExhausted={
              reply.focus_option !== null &&
              exhaustedFocusFens.includes(reply.focus_option.fen)
            }
            onPreview={(isPreviewing) => onViewChange({ isPreviewing })}
          />
        )}
        {isExpanded && (
          <div id={childrenId}>{renderGroups(after, depth + 1, stretch)}</div>
        )}
      </li>
    );
  };

  const renderGroup = (
    group: DrillTreeGroup,
    depth: number,
    stretch: ReadonlySet<string>,
    isOnly: boolean,
  ): ReactNode => {
    // An open stretch shows its own decisions one by one.
    const isInStretch = stretch.has(group.id);
    const run = isInStretch ? [] : onlyMoveStretch(index, group);
    if (run.length > 0) return renderStretch(run, depth);

    const isExpanded =
      group.player_move === null ||
      isOpen(group.id, isOnly || isInStretch || openGroupIds.has(group.id));
    const label = group.player_move && `After ${group.player_move}`;
    const listId = `${baseId}-${group.id}`;
    return (
      <div key={group.id} className="reply-tree__group">
        {label && (
          <button
            type="button"
            className="reply-tree__heading"
            aria-expanded={isExpanded}
            aria-controls={isExpanded ? listId : undefined}
            onClick={() => toggle(group.id, isExpanded)}
          >
            <Chevron isOpen={isExpanded} />
            <span>{label}</span> {count(group)}
          </button>
        )}
        {isExpanded && (
          <ul
            id={listId}
            className="reply-tree__replies"
            aria-label={label ? `Replies ${label.toLowerCase()}` : "Replies"}
          >
            {group.replies.map((reply) => renderReply(reply, depth, stretch))}
          </ul>
        )}
      </div>
    );
  };

  /** One line for decisions without a choice, on either side. */
  const renderStretch = (run: DrillTreeGroup[], depth: number): ReactNode => {
    const id = `s:${run[0].id}`;
    const isExpanded = isOpen(
      id,
      run.some((group) => view.visitedReplyIds.includes(group.replies[0].id)),
    );
    const last = run[run.length - 1].replies[0];
    const after = groupsAfter(index, last);
    const ids = new Set(run.map((group) => group.id));
    return (
      <div key={id} className="reply-tree__group">
        <button
          type="button"
          className="reply-tree__heading reply-tree__heading--stretch"
          aria-expanded={isExpanded}
          onClick={() => toggle(id, isExpanded)}
        >
          <Chevron isOpen={isExpanded} />
          <span>{stretchMoves(run)}</span>{" "}
          <span className="reply-tree__count">{`${run.length} replies`}</span>
        </button>
        {isExpanded
          ? isStepped
            ? run.map((group) => renderGroup(group, depth, ids, true))
            : renderGroup(run[0], depth, ids, true)
          : after.length > 0 &&
            (isStepped ? (
              <button
                type="button"
                className="reply-tree__continue"
                onClick={() => goTo(last.id)}
              >
                {`Replies after ${last.san}`}
              </button>
            ) : (
              isOpen(last.id, openReplyIds.has(last.id)) &&
              renderGroups(after, depth + 1, new Set())
            ))}
      </div>
    );
  };

  const renderGroups = (
    groups: DrillTreeGroup[],
    depth: number,
    stretch: ReadonlySet<string>,
  ): ReactNode => (
    <div
      className={
        depth > 0 && depth <= MAX_INDENT ? "reply-tree__indent" : undefined
      }
    >
      {groups.map((group) => renderGroup(group, depth, stretch, groups.length === 1))}
    </div>
  );

  if (!isStepped) return renderGroups(index.roots, 0, new Set());

  const placeReply = place === null ? null : index.replies.get(place)!;
  return (
    <>
      {placeReply && (
        <nav className="reply-tree__crumbs" aria-label="Position in the replies">
          <button type="button" onClick={() => goTo(null)}>
            {tree.anchor.opening_name}
          </button>
          {replyPath(index, place).map((reply) => (
            <button
              key={reply.id}
              type="button"
              aria-current={reply.id === place ? "step" : undefined}
              onClick={() => goTo(reply.id)}
            >
              {stepMoves(index, reply)}
            </button>
          ))}
        </nav>
      )}
      <div ref={stepRef} tabIndex={-1} className="reply-tree__step">
        {renderGroups(
          placeReply ? groupsAfter(index, placeReply) : index.roots,
          0,
          new Set(),
        )}
      </div>
    </>
  );
};

const DrillReplyTree = (props: DrillReplyTreeProps) => {
  const { tree, openingName, errorMessage, onRefresh, onBackToMoves } = props;
  const { status, data } = tree;
  const isEmpty = data !== null && data.groups.length === 0;
  // With the opponent to move at the opening, its own count belongs beside the name.
  const [root] = data?.groups ?? [];
  const isWaiting = status === "idle" || status === "loading";

  return (
    <section className="reply-tree" aria-label="Replies" aria-busy={isWaiting}>
      <header className="reply-tree__header">
        <h3>{data?.anchor.opening_name ?? openingName}</h3>
        {root && root.player_move === null && count(root)}
        {data && (
          <button
            type="button"
            className="reply-tree__refresh"
            onClick={onRefresh}
            disabled={isWaiting}
          >
            {isWaiting ? "Refreshing…" : "Refresh"}
          </button>
        )}
      </header>
      {errorMessage && (
        <p role="alert" className="drill-stop-error">
          {errorMessage}
        </p>
      )}
      {status === "error" && (
        <div className="reply-tree__notice" role="alert">
          <p>
            {data
              ? "Couldn't refresh the replies."
              : "Couldn't load the replies."}
          </p>
          <button type="button" className="chess-button" onClick={onRefresh}>
            Try again
          </button>
        </div>
      )}
      {!data && isWaiting && (
        <p className="reply-tree__notice" role="status">
          Loading replies…
        </p>
      )}
      {isEmpty && (
        <div className="reply-tree__notice">
          <p>{EMPTY_TREE_TEXT[data.empty_reason ?? "no_book_replies"]}</p>
          <button type="button" className="chess-button" onClick={onBackToMoves}>
            Back to moves
          </button>
        </div>
      )}
      {data && !isEmpty && (
        <div className="reply-tree__scroll">
          <ReplyTreeBody {...props} tree={data} />
          {data.root_truncated && (
            <p className="reply-tree__omitted">
              {`Some moves from ${data.anchor.opening_name} aren't shown.`}
            </p>
          )}
        </div>
      )}
    </section>
  );
};

export default memo(DrillReplyTree);

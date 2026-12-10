import { CrewArrow, crewStyle } from "@/components/crew/marks";
import type { CrewSlot } from "@/lib/crew/roster";

/** The run's agents: who is working, who has finished, and which worker is being watched. */
export function CrewTray({ slots, watchedWorker, canFollow, onFollow }: {
  slots: CrewSlot[];
  watchedWorker: number | null;
  canFollow: (workerId: number) => boolean;
  onFollow: (workerId: number) => void;
}) {
  return (
    <section className="crew-tray" data-crew-unit aria-label="Agents">
      <ul>
        {slots.map((slot) => {
          const { workerId } = slot;
          const body = (
            <>
              <span className="crew-seat" aria-hidden="true">{slot.member ? <CrewArrow member={slot.member} /> : <i />}</span>
              <span className="crew-who"><strong>{slot.label}</strong><small>{slot.detail}</small></span>
            </>
          );
          return (
            <li key={slot.id} data-state={slot.state} style={slot.member ? crewStyle(slot.member) : undefined}>
              {workerId !== null && canFollow(workerId)
                ? <button type="button" aria-pressed={workerId === watchedWorker} title={`Watch ${slot.label}: ${slot.detail}`} onClick={() => onFollow(workerId)}>{body}</button>
                : <div title={`${slot.label}: ${slot.detail}`}>{body}</div>}
            </li>
          );
        })}
      </ul>
    </section>
  );
}

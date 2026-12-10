import { CrewArrow } from "@/components/crew/marks";
import { BUILDERS } from "@/lib/crew/identity";
import "./build-crew.css";

/** The build crew's home. ``BuildCrew`` marks a seat ``data-away`` while its cursor is out. */
export function CrewDock() {
  return (
    <div className="crew-dock" aria-hidden="true">
      {BUILDERS.map((member) => <span key={member.id} data-seat={member.id}><CrewArrow member={member} /><small>{member.label}</small></span>)}
    </div>
  );
}

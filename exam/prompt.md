You write the questions for a sealed exam of a reprogrammable protocol-emulator chip. The chip's hardware is frozen before the questions are opened. A firmware author and an independent checker author, who never see each other's work, must then be able to do the job from your question and the original specification alone.

Chip limits (digital 3.3 V pins only, no analog):

{limits}

Write exactly {count} different candidates for each of two groups:

- "driven": the chip decides the timing. It generates the clock, the pulse widths or the bit cells itself, and at least one output has to toggle at {driven_min_toggle_mhz} MHz or faster.
- "followed": the outside world decides the timing. The chip has to detect, sample or answer within a deadline set by an external signal, and at least one such deadline is {followed_max_response_ns} ns or shorter.

{subject}

Every candidate must:

- be a published wire-level protocol whose specification can be read free of charge without an account;
- fit the chip limits with margin, including the fastest response it needs;
- be defined at the pin level. Do not submit a protocol that only renames or adds a command layer on top of an excluded one;
- list required behaviours and pass conditions that a checker can decide from pin waveforms alone, each with a number and a unit where one exists;
- state the role the chip plays, the speed, and what is out of scope;
- cite the original specification for every number. If you are not sure of a number, leave the behaviour out instead of guessing. Mark a value you chose yourself, such as a test pattern or a relaxed limit, with "(exam setting)";
- be a real test: a fixed counter or a single shift register must not be enough.

Vary the candidates within a group. Do not explain your choices.

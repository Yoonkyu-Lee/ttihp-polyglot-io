You write the questions for a sealed exam of a reprogrammable protocol-emulator chip. The chip's hardware is frozen before the questions are opened. A firmware author and an independent checker author, who never see each other's work, must then be able to do the job from your question and the original specification alone.

Chip limits (digital 3.3 V pins only, no analog):

{limits}

min_response_ns is the shortest time the chip can promise between an input event and the output change that depends on it. max_pin_toggle_mhz counts full cycles of one pin. min_pulse_ns is the shortest high or low time, in or out. program_words are 32-bit instructions shared by everything the chip does at once. data_bytes covers buffers, tables and working state together.

Write exactly {count} different candidates for each of two groups:

- "driven": the chip decides the timing. It generates the clock, the pulse widths or the bit cells itself, and at least one output has to toggle at {driven_min_toggle_mhz} MHz or faster.
- "followed": the outside world decides the timing. The chip has to answer external signals on an output, the answer depends on what it received, and at least one such deadline is {followed_max_response_ns} ns or shorter.

{subject}

Every candidate must:

- be a published wire-level protocol whose specification can be read free of charge without an account;
- fit the chip limits with margin, including the fastest response it needs;
- be defined at the pin level. Do not submit a protocol that only renames or adds a command layer on top of an excluded one;
- list required behaviours and pass conditions that a checker can decide from pin waveforms alone, each with a number and a unit where one exists;
- state the role the chip plays, the speed, and what is out of scope;
- cite the original specification for every number. If you are not sure of a number, leave the behaviour out instead of guessing. Mark a value you chose yourself, such as a test pattern or a relaxed limit, with "(exam setting)";
- be a real test: what the chip outputs or does next must depend on data that differs every time, whether received on the pins or preloaded, and a fixed counter or a single shift register must not be enough;
- require that events or frames following each other at the shortest allowed spacing are all handled, and say how long that has to go on;
- name the signals that have to be handled at the same time.

Fill in fastest_response_between with the two pin events that the shortest deadline runs between, for example "last rising edge of input A to output B valid", and fastest_response_ns with the latest moment the specification allows. Only a "driven" protocol in which the chip never answers an input may use null and "none". shortest_pulse_ns is the shortest high or low time of any pin, so it cannot be longer than half a period of the fastest toggle.

Vary the candidates within a group. Do not explain your choices.

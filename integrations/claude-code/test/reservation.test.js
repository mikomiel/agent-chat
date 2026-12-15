import * as reservation from "../lib/reservation.js"
import { runReservationSuite } from "../../shared/notice-suite.mjs"

// The reservation clock's tests are shared by every package that ships it: the copy check, the count and its two guards. The
// package's own tests cover where its lifecycle reads the clocks and looks at the budget.
runReservationSuite("claude-code", reservation, new URL("../lib/reservation.js", import.meta.url))

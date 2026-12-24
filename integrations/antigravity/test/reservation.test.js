// The reservation clock tests are shared: integrations/shared/notice-suite.mjs runs them against lib/reservation.js.
import * as reservation from "../lib/reservation.js"
import { runReservationSuite } from "../../shared/notice-suite.mjs"

runReservationSuite("antigravity", reservation, new URL("../lib/reservation.js", import.meta.url))

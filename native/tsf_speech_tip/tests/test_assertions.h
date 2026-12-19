#pragma once

// Included before any CRT header in test targets, including optimized builds.
#ifdef NDEBUG
#undef NDEBUG
#endif

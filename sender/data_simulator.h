#pragma once

#include "common/frame.h"

#include <cstddef>

namespace cmb::sender {

std::int32_t simulated_sample(std::uint64_t frame_id, std::size_t channel);
cmb::proto::Frame make_frame(std::uint64_t frame_id, std::uint64_t timestamp_ns, std::uint16_t module_id = 0);
void fill_frame(cmb::proto::Frame& frame, std::uint64_t frame_id, std::uint64_t timestamp_ns, std::uint16_t module_id = 0,
                std::uint16_t sample_rate_hz = cmb::proto::kSampleRateHz);

// Reproducible source stream shared by frame_gen (writes it to a file) and sender --gen-pattern
// (sends it live), so a receiver capture can be compared byte for byte with a frame_gen file
// without ever copying that file to the sender host. Frames must be generated in order from
// frame_id 0 because the random pattern carries xorshift state from frame to frame.
inline constexpr std::uint64_t kDefaultSeed = 0x434D4231ULL;

std::uint64_t normalize_seed(std::uint64_t seed);  // xorshift state must be nonzero
std::uint64_t xorshift64star(std::uint64_t& state);
std::uint64_t reproducible_timestamp_ns(std::uint64_t frame_id, std::uint16_t sample_rate_hz);
void fill_frame_reproducible(cmb::proto::Frame& frame, std::uint64_t frame_id, std::uint16_t module_id,
                             std::uint16_t sample_rate_hz, bool random, std::uint64_t& rng_state);

}  // namespace cmb::sender

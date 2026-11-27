#pragma once

/// PostgreSQL's native write barriers, the reference's `PostgresFences`: CHECK constraints added
/// `NOT VALID`, a bigint generation column, and a drain that takes the table's lock, so returning
/// from it proves every writer holding a conflicting lock has finished.

#include <map>
#include <optional>
#include <string>
#include <vector>

#include "sde/write_fence.hpp"

namespace sde {
class PostgresEngine;
}  // namespace sde

namespace sde::detail::postgres {

/// A table's relation as the catalogue reports it: `c.oid::text`, `c.relkind`, and whether it
/// inherits or is inherited from.
struct Relation {
  std::string identity;
  std::string kind;
  bool inherits = false;
};

/// The reserved write-epoch column as the catalogue reports it: whether it is a `bigint`, whether
/// it is `NOT NULL`, its `attgenerated`, and its default when it has one.
struct EpochColumn {
  bool typed = false;
  bool required = false;
  std::string generated;
  std::optional<std::string> expression;
};

/// An ordinary table without inheritance: the one relation whose column and constraints a fence
/// reads, and the only one `fence_metadata` takes.
[[nodiscard]] bool fenceable(const std::optional<Relation>& relation) noexcept;

/// A table's fence metadata from what the catalogue says of it: refused when there is no relation
/// (`EngineError`) or it is not an ordinary table (`MigrationRefused`). Shared by `Fences::metadata`
/// and a catalogue read, so both answer and refuse alike.
[[nodiscard]] FenceMetadata fence_metadata(const std::optional<Relation>& relation,
                                           const std::vector<EpochColumn>& columns,
                                           const std::map<std::string, std::string>& constraints);

class Fences final : public FenceBackend {
 public:
  explicit Fences(PostgresEngine& engine) noexcept : engine_(engine) {}

  FenceMetadata metadata(const std::string& table) override;
  void add_column(const std::string& table) override;
  void add_constraint(const std::string& table, const std::string& name,
                      const std::string& expression) override;
  void drop_constraint(const std::string& table, const std::string& name) override;
  void change_constraints(const std::string& table,
                          const std::vector<std::pair<std::string, std::string>>& add,
                          const std::vector<std::string>& drop) override;
  void drain(const std::string& table, const std::string& project_id,
             const std::string& hold) override;
  void restore(const std::string& table, const std::string& project_id,
               const std::string& hold) override;

 private:
  /// DDL runs outside an application's transaction, on a connection kept for it.
  void idle() const;

  PostgresEngine& engine_;
};

}  // namespace sde::detail::postgres

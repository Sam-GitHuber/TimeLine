/**
 * Who you've blocked. Blocking someone takes them out of search and every people
 * list, so this is the way back to an Unblock button. Ported from the web's
 * `BlockedPeopleSection.jsx`; it never says who has blocked *you*.
 */

import { useQuery } from '@tanstack/react-query';
import { Pressable, StyleSheet, Text, View } from 'react-native';

import { api, serverMessage } from '@/api';
import { BlockButton } from '@/components/BlockButton';
import { colors, fontSize, spacing } from '@/theme';

export function BlockedPeopleSection() {
  // Under ['users'] so blocking or unblocking anywhere refreshes it.
  const query = useQuery({
    queryKey: ['users', 'blocked'],
    queryFn: api.listBlockedUsers,
  });
  const people = query.data?.results;

  return (
    <View style={styles.section}>
      <Text style={styles.heading}>Blocked people</Text>
      <Text style={styles.hint}>
        They can’t message you or connect with you. Unblocking someone doesn’t
        reconnect you.
      </Text>
      {people?.length === 0 ? (
        <Text style={styles.note}>You haven’t blocked anyone.</Text>
      ) : people ? (
        people.map((person) => (
          <View key={person.id} style={styles.row}>
            <Text style={styles.name} numberOfLines={1}>
              {person.display_name}
            </Text>
            <BlockButton
              userId={person.id}
              displayName={person.display_name}
              isBlocked
            />
          </View>
        ))
      ) : query.isError ? (
        <>
          <Text style={styles.note}>
            {serverMessage(query.error, 'Couldn’t load who you’ve blocked.')}
          </Text>
          <Pressable
            onPress={() => query.refetch()}
            accessibilityRole="button"
            accessibilityLabel="Try loading blocked people again"
            hitSlop={8}
          >
            <Text style={styles.retry}>Try again</Text>
          </Pressable>
        </>
      ) : (
        <Text style={styles.note}>Loading…</Text>
      )}
    </View>
  );
}

const styles = StyleSheet.create({
  section: {
    marginTop: spacing.xl,
    paddingTop: spacing.lg,
    borderTopWidth: 1,
    borderTopColor: colors.line,
  },
  heading: { fontSize: fontSize.lg, fontWeight: '700', color: colors.ink },
  hint: {
    marginTop: spacing.xs,
    fontSize: fontSize.sm,
    lineHeight: 18,
    color: colors.inkSoft,
  },
  note: { marginTop: spacing.md, fontSize: fontSize.sm, color: colors.inkFaint },
  retry: {
    marginTop: spacing.sm,
    fontSize: fontSize.sm,
    fontWeight: '600',
    color: colors.accentDeep,
  },
  row: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'space-between',
    gap: spacing.md,
    paddingVertical: spacing.sm + 2,
    borderBottomWidth: 1,
    borderBottomColor: colors.line,
  },
  name: { flex: 1, fontSize: fontSize.base, color: colors.ink },
});
